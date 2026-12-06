import abc
import asyncio
import json
import os
import stat
from collections import deque
from mimetypes import guess_type
from random import choices as random_choices
from typing import (
    Any,
    AsyncGenerator,
    AsyncIterable,
    Deque,
    Dict,
    Generic,
    Iterable,
    Mapping,
    Optional,
    Sequence,
    Tuple,
    TypeVar,
    Union,
)

from baize.concurrency import run_in_threadpool
from baize.datastructures import URL
from baize.exceptions import MalformedRangeHeader, RangeNotSatisfiable
from baize.responses import (
    BaseResponse,
    FileResponseMixin,
    build_bytes_from_sse,
    iri_to_uri,
)
from baize.typing import Message, Protocol, Receive, Scope, Send, ServerSentEvent

from .helper import send_http_body, send_http_start


class Response(BaseResponse):
    """
    The parent class of all responses, whose objects can be used directly as ASGI
    application.
    """

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self.headers["content-length"] = "0"
        await send_http_start(send, self.status_code, self.list_headers(as_bytes=True))
        return await send_http_body(send)


_ContentType = TypeVar("_ContentType")


class SmallResponse(Response, abc.ABC, Generic[_ContentType]):
    """
    Abstract base class for small response objects.
    """

    media_type: str = ""
    charset = "utf-8"

    def __init__(
        self,
        content: _ContentType,
        status_code: int = 200,
        headers: Optional[Union[Mapping[str, str], Iterable[Tuple[str, str]]]] = None,
        media_type: Optional[str] = None,
        charset: Optional[str] = None,
    ) -> None:
        super().__init__(status_code, headers)
        self.content = content
        self.media_type = media_type or self.media_type
        self.charset = charset or self.charset

    @abc.abstractmethod
    async def render(self, content: _ContentType) -> bytes:
        raise NotImplementedError

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        body = await self.render(self.content)
        if body and "content-length" not in self.headers:
            content_length = str(len(body))
            self.headers["content-length"] = content_length
        content_type = self.media_type
        if content_type and "content-type" not in self.headers:
            if content_type.startswith("text/"):
                content_type += "; charset=" + self.charset
            self.headers["content-type"] = content_type
        await send_http_start(send, self.status_code, self.list_headers(as_bytes=True))
        await send_http_body(send, body)


class PlainTextResponse(SmallResponse[Union[bytes, str]]):
    media_type = "text/plain"

    async def render(self, content: Union[bytes, str]) -> bytes:
        return content.encode(self.charset) if isinstance(content, str) else content


class HTMLResponse(PlainTextResponse):
    media_type = "text/html"


class JSONResponse(SmallResponse[Any]):
    """
    `**kwargs` is used to accept all the parameters that `json.loads` can accept.
    """

    media_type = "application/json"

    def __init__(
        self,
        content: Any,
        status_code: int = 200,
        headers: Optional[Union[Mapping[str, str], Iterable[Tuple[str, str]]]] = None,
        **kwargs: Any,
    ) -> None:
        self.json_kwargs: Dict[str, Any] = {
            "ensure_ascii": False,
            "allow_nan": False,
            "indent": None,
            "separators": (",", ":"),
            "default": None,
        }
        self.json_kwargs.update(**kwargs)
        super().__init__(content, status_code=status_code, headers=headers)

    async def render(self, content: Any) -> bytes:
        return json.dumps(content, **self.json_kwargs).encode(self.charset)


class RedirectResponse(Response):
    def __init__(
        self,
        url: Union[str, URL],
        status_code: int = 307,
        headers: Optional[Union[Mapping[str, str], Iterable[Tuple[str, str]]]] = None,
    ) -> None:
        super().__init__(status_code=status_code, headers=headers)
        self.headers["location"] = iri_to_uri(str(url))


class _SharedReceive:
    """
    Per-request bounded coordinator around an ASGI `receive` callable.

    Serializes underlying `receive()` calls without child tasks so a body reader
    and any number of disconnect listeners do not race, deadlock, or drop
    uploaded `http.request` events (including empty `more_body=True` frames).

    Buffers at most 1 non-empty `http.request` chunk, or up to 2 messages when
    peeking past a single leading empty `body=b"", more_body=True` frame (such
    as `httpx.ASGITransport` emits on GET). If an application never reads a
    non-empty or multi-frame upload body, disconnect detection stays bounded
    rather than draining the upload stream.
    """

    def __init__(self, receive: Receive) -> None:
        self._raw = receive
        self._reading = False
        self._buffered: Deque[Message] = deque()
        self._request_eof = False
        self._disconnected = False
        self._changed: Optional[asyncio.Event] = None

    def _get_changed(self) -> asyncio.Event:
        if self._changed is None:
            self._changed = asyncio.Event()
        return self._changed

    def _notify(self) -> None:
        event = self._changed
        if event is not None:
            self._changed = None
            event.set()

    def _can_peek(self) -> bool:
        if self._request_eof or not self._buffered:
            return True
        if len(self._buffered) == 1:
            first = self._buffered[0]
            return (
                first.get("type") == "http.request"
                and not first.get("body", b"")
                and bool(first.get("more_body", False))
            )
        return False

    async def receive(self) -> Message:
        while True:
            if self._buffered:
                message = self._buffered.popleft()
                self._notify()
                return message
            if self._disconnected:
                return {"type": "http.disconnect"}
            if self._reading:
                await self._get_changed().wait()
                continue
            self._reading = True
            try:
                message = await self._raw()
                if message["type"] == "http.disconnect":
                    self._disconnected = True
                elif message["type"] == "http.request" and not message.get(
                    "more_body", False
                ):
                    self._request_eof = True
                return message
            finally:
                self._reading = False
                self._notify()

    async def wait_disconnect(self) -> None:
        while not self._disconnected:
            if self._reading or not self._can_peek():
                await self._get_changed().wait()
                continue
            was_eof = self._request_eof
            self._reading = True
            try:
                message = await self._raw()
                if message["type"] == "http.disconnect":
                    self._disconnected = True
                    return
                if message["type"] == "http.request":
                    if not message.get("more_body", False):
                        self._request_eof = True
                    if not was_eof:
                        self._buffered.append(message)
            finally:
                self._reading = False
                self._notify()
            if was_eof:
                await asyncio.sleep(0)

    async def probe_disconnect(self) -> bool:
        if self._disconnected:
            return True
        if self._reading or not self._can_peek():
            await asyncio.sleep(0)
            return self._disconnected
        was_eof = self._request_eof
        self._reading = True
        try:
            message = await asyncio.wait_for(self._raw(), timeout=0.0000001)
            if message["type"] == "http.disconnect":
                self._disconnected = True
                return True
            if message["type"] == "http.request":
                if not message.get("more_body", False):
                    self._request_eof = True
                if not was_eof:
                    self._buffered.append(message)
            return False
        except asyncio.TimeoutError:
            return False
        finally:
            self._reading = False
            self._notify()


def _get_shared_receive(receive: Receive) -> Optional[_SharedReceive]:
    shared = getattr(receive, "__self__", None)
    return shared if isinstance(shared, _SharedReceive) else None


def _unwrap_receive(receive: Receive) -> Receive:
    shared = _get_shared_receive(receive)
    return receive if shared is None else shared._raw


def share_receive(receive: Receive) -> Receive:
    """
    Wrap an ASGI `receive` callable so a request body reader (such as `Request`)
    and disconnect listeners (such as `StreamResponse` or `SendEventResponse`)
    can safely share it within the same request without racing or losing
    uploaded `http.request` body chunks.

    Idempotent: calling `share_receive()` on an already-wrapped callable returns
    it unchanged. `@middleware`, `@request_response`, and
    `NextResponse.from_app()` apply this automatically; raw ASGI apps combining
    `Request` with streaming responses can call `receive = share_receive(receive)`
    explicitly.
    """
    if _get_shared_receive(receive) is not None:
        return receive
    return _SharedReceive(receive).receive


class StreamingResponse(Response, abc.ABC, Generic[_ContentType]):
    def __init__(
        self,
        iterable: AsyncIterable[_ContentType],
        status_code: int = 200,
        headers: Optional[Union[Mapping[str, str], Iterable[Tuple[str, str]]]] = None,
    ) -> None:
        super().__init__(status_code, headers)
        self.iterable = iterable
        self._client_closed = False

    @abc.abstractmethod
    async def render_stream(self) -> AsyncGenerator[bytes, None]:
        raise NotImplementedError
        yield

    async def wait_close(self, receive: Receive) -> None:
        shared = _get_shared_receive(receive)
        if shared is not None:
            await shared.wait_disconnect()
            self._client_closed = True
            return
        while not self._client_closed:
            message = await receive()
            self._client_closed = message["type"] == "http.disconnect"
            if not self._client_closed:
                await asyncio.sleep(0)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        self._client_closed = False
        await send_http_start(send, self.status_code, self.list_headers(as_bytes=True))
        wait_close_future = asyncio.ensure_future(self.wait_close(receive))
        generator = self.render_stream()
        try:
            while not self._client_closed:
                chunk = await generator.asend(None)
                if self._client_closed:
                    break
                await send_http_body(send, chunk, more_body=True)
        except StopAsyncIteration:
            pass
        finally:
            wait_close_future.cancel()
            await generator.aclose()
            if wait_close_future.done() and not wait_close_future.cancelled():
                wait_close_future.exception()

        return await send_http_body(send)


class StreamResponse(StreamingResponse[bytes]):
    def __init__(
        self,
        iterable: AsyncIterable[bytes],
        status_code: int = 200,
        headers: Optional[Union[Mapping[str, str], Iterable[Tuple[str, str]]]] = None,
        content_type: str = "application/octet-stream",
    ) -> None:
        super().__init__(iterable, status_code, headers)
        self.headers["Content-Type"] = content_type

    async def render_stream(self) -> AsyncGenerator[bytes, None]:
        try:
            async for chunk in self.iterable:
                yield chunk
        finally:
            g = self.iterable
            if hasattr(g, "aclose"):
                await g.aclose()  # type: ignore


class SendEventResponse(StreamingResponse[ServerSentEvent]):
    """
    Server-sent events response.

    When the cilent closes the connection, the generator will be closed.
    Use `try-finally` to clean up resources.

    ```python
    async def generator():
        try:
            while True:
                yield ServerSentEvent()
        finally:
            print("generator closed")

    response = SendEventResponse(generator())
    ```
    """

    required_headers = {
        "Cache-Control": "no-cache",
        "Connection": "keep-alive",
        "Content-Type": "text/event-stream",
    }

    def __init__(
        self,
        iterable: AsyncIterable[ServerSentEvent],
        status_code: int = 200,
        headers: Optional[Union[Mapping[str, str], Iterable[Tuple[str, str]]]] = None,
        *,
        ping_interval: float = 3,
        charset: str = "utf-8",
    ) -> None:
        super().__init__(iterable, status_code, headers)
        for key, value in self.required_headers.items():
            self.headers.setdefault(key, value)
        self.headers["Content-Type"] += f"; charset={charset}"
        self.ping_interval = ping_interval
        self.charset = charset

    async def render_stream(self) -> AsyncGenerator[bytes, None]:
        q: "asyncio.Queue[ServerSentEvent | None]" = asyncio.Queue(maxsize=1)

        should_stop = False

        async def push() -> None:
            nonlocal should_stop

            try:
                i = self.iterable.__aiter__()

                while not should_stop:
                    try:
                        await q.put(await i.__anext__())
                    except StopAsyncIteration:
                        should_stop = True
            finally:
                await q.put(None)
                g = self.iterable
                if hasattr(g, "aclose"):
                    await g.aclose()  # type: ignore

        push_future = asyncio.ensure_future(push())

        try:
            while not (push_future.done() and q.empty()):
                try:
                    event = await asyncio.wait_for(q.get(), timeout=self.ping_interval)
                    if event is None:
                        break
                    yield build_bytes_from_sse(event, self.charset)
                except asyncio.TimeoutError:
                    yield b": ping\n\n"
        finally:
            should_stop = True
            while not q.empty():
                q.get_nowait()  # pragma: no cover
            if not push_future.cancel():
                exc = push_future.exception()
                if exc is not None:
                    raise exc


class Sendfile(Protocol):
    async def __call__(
        self,
        file_descriptor: int,
        offset: Optional[int] = None,
        count: Optional[int] = None,
        more_body: bool = False,
    ) -> None:
        pass


if os.name == "nt":  # pragma: py-no-win32

    async def open_for_sendfile(
        path: Union[str, bytes, "os.PathLike[str]", "os.PathLike[bytes]"],
    ) -> int:
        return await run_in_threadpool(os.open, path, os.O_RDONLY | os.O_BINARY)  # type: ignore[attr-defined]

else:  # pragma: py-win32

    async def open_for_sendfile(
        path: Union[str, bytes, "os.PathLike[str]", "os.PathLike[bytes]"],
    ) -> int:
        return await run_in_threadpool(os.open, path, os.O_RDONLY)


class FileResponse(Response, FileResponseMixin):
    """
    File response.

    It will automatically determine whether to send only headers
    and the range of files that need to be sent.
    """

    def __init__(
        self,
        filepath: str,
        headers: Optional[Union[Mapping[str, str], Iterable[Tuple[str, str]]]] = None,
        content_type: Optional[str] = None,
        download_name: Optional[str] = None,
        stat_result: Optional[os.stat_result] = None,
        chunk_size: int = 4096 * 64,
    ) -> None:
        super().__init__(headers=headers)
        self.filepath = filepath
        self.content_type = (
            content_type
            or guess_type(download_name or os.path.basename(filepath))[0]
            or "application/octet-stream"
        )
        self.download_name = download_name
        self.stat_result = stat_result or os.stat(filepath)
        if stat.S_ISDIR(self.stat_result.st_mode):
            raise IsADirectoryError(f"{filepath} is a directory")
        self.chunk_size = chunk_size
        self.headers.update(
            self.generate_common_headers(
                self.filepath, self.content_type, self.download_name, self.stat_result
            )
        )

    def create_send_or_zerocopy(self, scope: Scope, send: Send) -> Sendfile:
        """
        https://asgi.readthedocs.io/en/latest/extensions.html#zero-copy-send
        """
        if (
            "extensions" in scope
            and "http.response.zerocopysend" in scope["extensions"]
        ):  # pragma: no cover

            async def sendfile(
                file_descriptor: int,
                offset: Optional[int] = None,
                count: Optional[int] = None,
                more_body: bool = False,
            ) -> None:
                message = {
                    "type": "http.response.zerocopysend",
                    "file": file_descriptor,
                    "more_body": more_body,
                }
                if offset is not None:
                    message["offset"] = offset
                if count is not None:
                    message["count"] = count
                await send(message)

            return sendfile
        else:

            async def fake_sendfile(
                file_descriptor: int,
                offset: Optional[int] = None,
                count: Optional[int] = None,
                more_body: bool = False,
            ) -> None:
                if offset is not None:
                    await run_in_threadpool(
                        os.lseek, file_descriptor, offset, os.SEEK_SET
                    )

                here = 0
                should_stop = False
                if count is None:
                    length = self.chunk_size
                    while not should_stop:
                        data = await run_in_threadpool(os.read, file_descriptor, length)
                        if len(data) == length:
                            await send_http_body(send, data, more_body=True)
                        else:
                            await send_http_body(send, data, more_body=more_body)
                            should_stop = True
                else:
                    while not should_stop:
                        length = min(self.chunk_size, count - here)
                        should_stop = length == count - here
                        here += length
                        data = await run_in_threadpool(os.read, file_descriptor, length)
                        await send_http_body(
                            send, data, more_body=more_body if should_stop else True
                        )

            return fake_sendfile

    async def handle_all(
        self, send_header_only: bool, file_size: int, scope: Scope, send: Send
    ) -> None:
        self.headers["content-type"] = str(self.content_type)
        self.headers["content-length"] = str(file_size)
        await send_http_start(send, 200, self.list_headers(as_bytes=True))
        if send_header_only:
            return await send_http_body(send)

        sendfile = self.create_send_or_zerocopy(scope, send)
        file_descriptor = await open_for_sendfile(self.filepath)
        try:
            await sendfile(file_descriptor)
        finally:
            await run_in_threadpool(os.close, file_descriptor)

    async def handle_single_range(
        self,
        send_header_only: bool,
        file_size: int,
        scope: Scope,
        send: Send,
        start: int,
        end: int,
    ) -> None:
        self.headers["content-range"] = f"bytes {start}-{end - 1}/{file_size}"
        self.headers["content-type"] = str(self.content_type)
        self.headers["content-length"] = str(end - start)
        await send_http_start(send, 206, self.list_headers(as_bytes=True))
        if send_header_only:
            return await send_http_body(send)

        sendfile = self.create_send_or_zerocopy(scope, send)
        file_descriptor = await open_for_sendfile(self.filepath)
        try:
            await sendfile(file_descriptor, start, end - start)
        finally:
            await run_in_threadpool(os.close, file_descriptor)

    async def handle_several_ranges(
        self,
        send_header_only: bool,
        file_size: int,
        scope: Scope,
        send: Send,
        ranges: Sequence[Tuple[int, int]],
    ) -> None:
        boundary = "".join(random_choices("abcdefghijklmnopqrstuvwxyz0123456789", k=13))
        self.headers["content-type"] = f"multipart/byteranges; boundary={boundary}"
        content_length, generate_headers = self.generate_multipart(
            ranges, boundary, file_size, self.content_type
        )
        self.headers["content-length"] = str(content_length)
        await send_http_start(send, 206, self.list_headers(as_bytes=True))
        if send_header_only:
            return await send_http_body(send)
        sendfile = self.create_send_or_zerocopy(scope, send)
        file_descriptor = await open_for_sendfile(self.filepath)
        try:
            for start, end in ranges:
                await send_http_body(send, generate_headers(start, end), more_body=True)
                await sendfile(file_descriptor, start, end - start, True)
                await send_http_body(send, b"\n", more_body=True)
            return await send_http_body(send, f"--{boundary}--\n".encode("ascii"))
        finally:
            await run_in_threadpool(os.close, file_descriptor)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        send_header_only = scope["method"] == "HEAD"

        stat_result = self.stat_result
        file_size = stat_result.st_size

        http_range, http_if_range = "", ""
        for key, value in scope["headers"]:
            if key == b"range":
                http_range = value.decode("latin-1")
            elif key == b"if-range":
                http_if_range = value.decode("latin-1")

        if http_range == "" or (
            http_if_range != "" and not self.judge_if_range(http_if_range, stat_result)
        ):
            return await self.handle_all(send_header_only, file_size, scope, send)

        try:
            ranges = self.parse_range(http_range, file_size)
        except (MalformedRangeHeader, RangeNotSatisfiable) as exception:
            await send_http_start(
                send,
                exception.status_code,
                [
                    (k.encode("latin-1"), v.encode("latin-1"))
                    for k, v in (exception.headers or {}).items()
                ],
            )
            return await send_http_body(
                send,
                b"" if exception.content is None else exception.content.encode("utf8"),
            )

        if len(ranges) == 1:
            start, end = ranges[0]
            return await self.handle_single_range(
                send_header_only, file_size, scope, send, start, end
            )
        else:
            return await self.handle_several_ranges(
                send_header_only, file_size, scope, send, ranges
            )
