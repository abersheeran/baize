import asyncio
import functools
from collections import deque
from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    AsyncIterator,
    Awaitable,
    Callable,
    Mapping,
    MutableMapping,
)
from typing import Any, Optional

from ..datastructures import Headers
from ..typing import ASGIApp, Message, Receive, Scope, Send
from .helper import send_http_body, send_http_start
from .requests import Request
from .responses import Response, StreamingResponse


class PipeStream(AsyncIterator[bytes]):
    def __init__(self) -> None:
        self._chunks: deque[bytes] = deque()
        self._not_empty = asyncio.Event()
        self._not_full = asyncio.Event()
        self._not_full.set()
        self._pushed_eof = False
        self._drained = False
        self._closed = False
        self._exception: Optional[BaseException] = None

    async def push(self, chunk: bytes) -> None:
        while True:
            if self._pushed_eof:
                raise RuntimeError("Cannot push chunk after push EOF.")
            if self._closed or self._exception is not None:
                await asyncio.sleep(0)
                return
            if not self._chunks:
                break
            await self._not_full.wait()
        self._chunks.append(chunk)
        self._not_full.clear()
        self._not_empty.set()

    async def push_eof(self) -> None:
        self._pushed_eof = True
        self._not_empty.set()
        self._not_full.set()

    def set_exception(self, exc: BaseException) -> None:
        if self._closed:
            return
        self._exception = exc
        self._not_empty.set()
        self._not_full.set()

    def close(self) -> None:
        self._closed = True
        self._chunks.clear()
        self._exception = None
        self._not_empty.set()
        self._not_full.set()

    async def __anext__(self) -> bytes:
        while not self._closed:
            if self._chunks:
                chunk = self._chunks.popleft()
                self._not_full.set()
                if not self._pushed_eof and self._exception is None:
                    self._not_empty.clear()
                return chunk
            if self._exception is not None:
                raise self._exception
            if self._pushed_eof:
                self._drained = True
                break
            await self._not_empty.wait()
        raise StopAsyncIteration


class NextRequest(Request, MutableMapping[str, Any]):
    def __setitem__(self, name: str, value: Any) -> None:
        self._scope[name] = value

    def __delitem__(self, name: str) -> None:
        del self._scope[name]

    def stream(self) -> AsyncIterator[bytes]:
        raise RuntimeError("Cannot read request body in middleware.")


async def _abort_task(task: "asyncio.Task[None]") -> None:
    outer_cancelled = False
    if not task.done():
        done = asyncio.Event()
        task.add_done_callback(lambda _: done.set())
        task.cancel()
        while not done.is_set():
            try:
                await done.wait()
            except asyncio.CancelledError:
                outer_cancelled = True
                if not task.done():
                    task.cancel()
    if not task.cancelled():
        exc = task.exception()
        if exc is not None and not isinstance(exc, Exception):
            raise exc
    if outer_cancelled:
        raise asyncio.CancelledError


def _noop() -> None:
    pass


def _prepare_downstream_scope(scope: Scope) -> tuple[Scope, Callable[[], None]]:
    extensions = scope.get("extensions")
    if not isinstance(extensions, Mapping) or not any(
        isinstance(key, str) and key.startswith("http.response.") for key in extensions
    ):
        return scope, _noop

    downstream_scope = dict(scope)
    downstream_scope["extensions"] = {
        key: value
        for key, value in extensions.items()
        if not (isinstance(key, str) and key.startswith("http.response."))
    }
    baseline = dict(downstream_scope)

    def sync_scope() -> None:
        nonlocal baseline
        for key in baseline.keys() - downstream_scope.keys():
            if key != "extensions":
                scope.pop(key, None)
        # In-place edits to values are already shared by the shallow copy.
        for key, value in downstream_scope.items():
            if key != "extensions" and (
                key not in baseline or baseline[key] is not value
            ):
                scope[key] = value
        baseline = dict(downstream_scope)

    return downstream_scope, sync_scope


class NextResponse(StreamingResponse[bytes]):
    """
    This is a response object for middleware.
    """

    def __init__(
        self,
        iterable: AsyncIterable[bytes],
        status_code: int = 200,
        headers: Optional[Mapping[str, str]] = None,
        *,
        _task: Optional["asyncio.Task[None]"] = None,
    ) -> None:
        super().__init__(iterable, status_code, headers)
        self._origin_iterable = iterable
        self._pipe = iterable if isinstance(iterable, PipeStream) else None
        self._task = _task
        self._closed = False
        self._stream_iterator: Optional[AsyncIterator[bytes]] = None
        self._closed_iterables: list[object] = []

    @property
    def _body_complete(self) -> bool:
        # An app may send EOF while its final chunk is still buffered.
        return self._pipe is not None and self._pipe._drained

    async def render_stream(self) -> AsyncGenerator[bytes, None]:
        if self._closed:
            return
        finished = False
        try:
            iterator = self.iterable.__aiter__()
            self._stream_iterator = iterator
            async for chunk in iterator:
                yield chunk
            finished = self._pipe is None or self._body_complete
        finally:
            self._closed = True
            if not finished:
                await self.aclose()
            else:
                await self._close_iterables(close_pipe=False)

    async def _close_iterables(self, *, close_pipe: bool) -> None:
        outer_cancelled = False
        first_error: Optional[BaseException] = None
        for iterable in (
            self._stream_iterator,
            self.iterable,
            self._origin_iterable,
        ):
            if iterable is None:
                continue
            if isinstance(iterable, PipeStream) and not close_pipe:
                continue
            if any(iterable is closed for closed in self._closed_iterables):
                continue
            self._closed_iterables.append(iterable)
            try:
                if isinstance(iterable, PipeStream):
                    iterable.close()
                else:
                    close = getattr(iterable, "aclose", None)
                    if close is not None:
                        await close()
            except asyncio.CancelledError:
                outer_cancelled = True
            except BaseException as exc:
                if first_error is None or (
                    isinstance(first_error, Exception)
                    and not isinstance(exc, Exception)
                ):
                    first_error = exc
        if first_error is not None and not isinstance(first_error, Exception):
            raise first_error
        if outer_cancelled:
            raise asyncio.CancelledError
        if first_error is not None:
            raise first_error

    def _close_pipe(self) -> None:
        if self._pipe is not None and not any(
            self._pipe is closed for closed in self._closed_iterables
        ):
            self._closed_iterables.append(self._pipe)
            self._pipe.close()

    async def aclose(self) -> None:
        self._closed = True
        task, self._task = self._task, None
        outer_cancelled = False
        fatal_error: Optional[BaseException] = None
        if task is not None:
            if not task.done():
                task.cancel()
            self._close_pipe()
            try:
                await _abort_task(task)
            except asyncio.CancelledError:
                outer_cancelled = True
            except BaseException as exc:
                fatal_error = exc
        try:
            await self._close_iterables(close_pipe=True)
        except asyncio.CancelledError:
            outer_cancelled = True
        except Exception:
            pass
        except BaseException as exc:
            if fatal_error is None:
                fatal_error = exc
        if fatal_error is not None:
            raise fatal_error
        if outer_cancelled:
            raise asyncio.CancelledError

    async def wait(self) -> None:
        """Wait for the downstream application after consuming the response body."""
        task, self._task = self._task, None
        if task is None:
            return
        if not task.done():
            done = asyncio.Event()
            task.add_done_callback(lambda _: done.set())
            try:
                await done.wait()
            except asyncio.CancelledError:
                if not task.done():
                    task.cancel()
                self._close_pipe()
                await _abort_task(task)
                raise
        if task.cancelled():
            raise asyncio.CancelledError
        exc = task.exception()
        if exc is not None:
            raise exc

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await send_http_start(
                send, self.status_code, self.list_headers(as_bytes=True)
            )
            stream = self.render_stream()
            try:
                async for chunk in stream:
                    await send_http_body(send, chunk, more_body=True)
            finally:
                await stream.aclose()
            await send_http_body(send)
            await self.wait()
        except BaseException:
            await self.aclose()
            raise

    @classmethod
    async def from_app(cls, app: ASGIApp, request: NextRequest) -> "NextResponse":
        """
        This is a helper method to convert a ASGI application into a NextResponse object.
        """
        response_started: asyncio.Future[tuple[int, Headers]] = (
            asyncio.get_running_loop().create_future()
        )
        body = PipeStream()
        body_complete = False
        downstream_scope, sync_scope = _prepare_downstream_scope(request._scope)

        async def send(message: Message) -> None:
            nonlocal body_complete
            if message["type"] == "http.response.start":
                if response_started.done():
                    raise RuntimeError("ASGI application started the response twice.")
                status_code = message["status"]
                headers = Headers(
                    [
                        (k.decode("latin-1"), v.decode("latin-1"))
                        for k, v in message.get("headers", [])
                    ]
                )
                sync_scope()
                response_started.set_result((status_code, headers))
            elif message["type"] == "http.response.body":
                if not response_started.done():
                    raise RuntimeError(
                        "ASGI application sent body before response start."
                    )
                if body_complete:
                    raise RuntimeError("ASGI application sent body after response end.")
                chunk = message.get("body", b"")
                if chunk:
                    await body.push(chunk)
                if not message.get("more_body", False):
                    body_complete = True
                    await body.push_eof()
            else:
                raise RuntimeError(
                    f"Unsupported ASGI response message type: {message['type']!r}."
                )

        async def run_app() -> None:
            nonlocal body_complete
            try:
                await app(downstream_scope, request._receive, send)
            except asyncio.CancelledError as exc:
                if not response_started.done():
                    body.close()
                    response_started.cancel()
                elif not body_complete:
                    body.set_exception(exc)
                raise
            except Exception as exc:
                if not response_started.done():
                    response_started.set_exception(exc)
                elif not body_complete and not body._closed:
                    body.set_exception(exc)
                else:
                    raise
            except BaseException as exc:
                if not response_started.done():
                    body.close()
                    response_started.set_exception(exc)
                elif not body_complete and not body._closed:
                    body.set_exception(exc)
                raise
            else:
                if not response_started.done():
                    response_started.set_exception(
                        RuntimeError(
                            "ASGI application returned without sending 'http.response.start'."
                        )
                    )
                elif not body_complete:
                    body_complete = True
                    await body.push_eof()
            finally:
                sync_scope()

        task = asyncio.create_task(run_app())
        try:
            status_code, headers = await response_started
        except BaseException:
            if not response_started.done():
                response_started.cancel()
            if not task.done():
                task.cancel()
            body.close()
            await _abort_task(task)
            raise
        return NextResponse(body, status_code, headers, _task=task)


async def _aclose_all(responses: list[NextResponse]) -> None:
    outer_cancelled = False
    fatal_error: Optional[BaseException] = None
    for response in responses:
        try:
            await response.aclose()
        except asyncio.CancelledError:
            outer_cancelled = True
        except BaseException as exc:
            if fatal_error is None:
                fatal_error = exc
    if fatal_error is not None:
        raise fatal_error
    if outer_cancelled:
        raise asyncio.CancelledError


def middleware(
    handler: Callable[
        [NextRequest, Callable[[NextRequest], Awaitable[NextResponse]]],
        Awaitable[Response],
    ],
) -> Callable[[ASGIApp], ASGIApp]:
    """
    This can turn a callable object into a middleware for ASGI application.

    ```python
    @middleware
    async def m(
        request: NextRequest, next_call: Callable[[NextRequest], Awaitable[NextResponse]]
    ) -> Response:
        ...
        response = await next_call(request)
        ...
        return response

    @m
    @request_response
    async def v(request: Request) -> Response:
        ...

    # OR

    @m
    async def asgi(scope: Scope, receive: Receive, send: Send) -> None:
        ...
    ```
    """

    @functools.wraps(handler)
    def d(app: ASGIApp) -> ASGIApp:
        """
        This is the actual middleware.
        """

        @functools.wraps(app)
        async def asgi(scope: Scope, receive: Receive, send: Send) -> None:
            if scope["type"] != "http":
                await app(scope, receive, send)
                return
            request = NextRequest(scope, receive, send)
            next_responses: list[NextResponse] = []

            async def next_call(request: NextRequest) -> NextResponse:
                next_response = await NextResponse.from_app(app, request)
                next_responses.append(next_response)
                return next_response

            try:
                response = await handler(request, next_call)
                await response(scope, receive, send)
                for next_response in next_responses:
                    if next_response._body_complete:
                        await next_response.wait()
                    else:
                        await next_response.aclose()
            except BaseException:
                await _aclose_all(next_responses)
                raise

        return asgi

    return d
