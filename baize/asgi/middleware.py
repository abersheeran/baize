import asyncio
import functools
from collections.abc import (
    AsyncGenerator,
    AsyncIterable,
    AsyncIterator,
    Awaitable,
    Callable,
    Iterable,
    Mapping,
    MutableMapping,
)
from typing import Any, Optional, Union

from ..datastructures import Headers
from ..typing import ASGIApp, Message, Receive, Scope, Send
from .helper import send_http_body, send_http_start
from .requests import Request
from .responses import Response, StreamingResponse, share_receive


class PipeStream(AsyncIterator[bytes]):
    def __init__(self) -> None:
        self._chunk: Optional[bytes] = None
        self._not_empty = asyncio.Event()
        self._not_full = asyncio.Event()
        self._not_full.set()
        self._eof = False
        self._drained = False
        self._closed = False
        self._exception: Optional[BaseException] = None

    async def push(self, chunk: bytes) -> None:
        while True:
            if self._eof:
                raise RuntimeError("Cannot push chunk after push EOF.")
            if self._closed or self._exception is not None:
                await asyncio.sleep(0)
                return
            if self._chunk is None:
                break
            await self._not_full.wait()
        self._chunk = chunk
        self._not_full.clear()
        self._not_empty.set()

    async def push_eof(self) -> None:
        self._eof = True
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
        self._chunk = None
        self._exception = None
        self._not_empty.set()
        self._not_full.set()

    async def __anext__(self) -> bytes:
        while not self._closed:
            if self._chunk is not None:
                chunk, self._chunk = self._chunk, None
                self._not_full.set()
                if not self._eof and self._exception is None:
                    self._not_empty.clear()
                return chunk
            if self._exception is not None:
                raise self._exception
            if self._eof:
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


class _Downstream:
    def __init__(self, pipe: PipeStream, task: "asyncio.Task[None]") -> None:
        self.pipe = pipe
        self.task: Optional["asyncio.Task[None]"] = task
        self._aborting = False

    @property
    def body_complete(self) -> bool:
        # An app may send EOF while its final chunk is still buffered.
        return self.pipe._drained

    def close_pipe(self) -> None:
        if not self.pipe._closed:
            self.pipe.close()

    def cancel(self) -> None:
        task = self.task
        if task is not None and not task.done() and not self._aborting:
            self._aborting = True
            task.cancel()
        self.close_pipe()

    async def aclose(self) -> None:
        task = self.task
        self.cancel()
        if task is None:
            return

        outer_cancelled = False
        while not task.done():
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError:
                outer_cancelled = True
                if not task.done():
                    task.cancel()
        self.task = None
        if not task.cancelled():
            exc = task.exception()
            if exc is not None and not isinstance(exc, Exception):
                raise exc
        if outer_cancelled:
            raise asyncio.CancelledError

    async def wait(self) -> None:
        task = self.task
        if task is None:
            return
        if not task.done():
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError:
                await self.aclose()
                raise
        self.task = None
        if task.cancelled():
            raise asyncio.CancelledError
        exc = task.exception()
        if exc is not None:
            raise exc


class NextResponse(StreamingResponse[bytes]):
    """
    This is a response object for middleware.
    """

    def __init__(
        self,
        iterable: AsyncIterable[bytes],
        status_code: int = 200,
        headers: Optional[Union[Mapping[str, str], Iterable[tuple[str, str]]]] = None,
    ) -> None:
        super().__init__(iterable, status_code, headers)
        self._origin_iterable = iterable
        self._downstream: Optional[_Downstream] = None
        self._closed = False
        self._stream_iterator: Optional[AsyncIterator[bytes]] = None
        self._closed_iterables: list[object] = []
        self._closing_iterables: Optional[
            tuple[Optional["asyncio.Task[Any]"], asyncio.Event]
        ] = None

    @property
    def _pipe(self) -> Optional[PipeStream]:
        return None if self._downstream is None else self._downstream.pipe

    @property
    def _task(self) -> Optional["asyncio.Task[None]"]:
        return None if self._downstream is None else self._downstream.task

    @property
    def _body_complete(self) -> bool:
        return self._downstream is not None and self._downstream.body_complete

    async def render_stream(self) -> AsyncGenerator[bytes, None]:
        if self._closed or self._stream_iterator is not None:
            return
        completed = False
        try:
            iterator = self.iterable.__aiter__()
            self._stream_iterator = iterator
            async for chunk in iterator:
                yield chunk
            completed = True
        finally:
            self._closed = True
            if not completed:
                await self.aclose()
            elif self._downstream is not None and not self._body_complete:
                await self._aclose(suppress_errors=False)
            else:
                await self._close_iterables()

    async def _close_iterables(self) -> None:
        current = asyncio.current_task()
        while self._closing_iterables is not None:
            owner, done = self._closing_iterables
            if owner is current:
                return
            await done.wait()

        done = asyncio.Event()
        self._closing_iterables = (current, done)
        outer_cancelled = False
        first_error: Optional[BaseException] = None
        try:
            for iterable in (
                self._stream_iterator,
                self.iterable,
                self._origin_iterable,
            ):
                if iterable is None or isinstance(iterable, PipeStream):
                    continue
                if any(iterable is closed for closed in self._closed_iterables):
                    continue
                try:
                    close = getattr(iterable, "aclose", None)
                    if close is not None:
                        self._closed_iterables.append(iterable)
                        await close()
                except asyncio.CancelledError:
                    outer_cancelled = True
                except BaseException as exc:
                    if first_error is None or (
                        isinstance(first_error, Exception)
                        and not isinstance(exc, Exception)
                    ):
                        first_error = exc
        finally:
            self._closing_iterables = None
            done.set()
        if first_error is not None and not isinstance(first_error, Exception):
            raise first_error
        if outer_cancelled:
            raise asyncio.CancelledError
        if first_error is not None:
            raise first_error

    def _cancel_downstream(self) -> None:
        self._closed = True
        if self._downstream is not None:
            self._downstream.cancel()

    async def aclose(self) -> None:
        await self._aclose(suppress_errors=True)

    async def _aclose(self, *, suppress_errors: bool) -> None:
        self._closed = True
        outer_cancelled = False
        error: Optional[BaseException] = None
        if self._downstream is not None:
            try:
                await self._downstream.aclose()
            except asyncio.CancelledError:
                outer_cancelled = True
            except BaseException as exc:
                error = exc
        try:
            await self._close_iterables()
        except asyncio.CancelledError:
            outer_cancelled = True
        except Exception as exc:
            if not suppress_errors and error is None:
                error = exc
        except BaseException as exc:
            if error is None:
                error = exc
        if error is not None and not isinstance(error, Exception):
            raise error
        if outer_cancelled:
            raise asyncio.CancelledError
        if error is not None:
            raise error

    async def wait(self) -> None:
        """Wait for the downstream application after consuming the response body."""
        if self._downstream is not None:
            await self._downstream.wait()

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
        return await cls._from_app(app, request)

    @classmethod
    async def _from_app(
        cls,
        app: ASGIApp,
        request: NextRequest,
        *,
        on_start: Optional[Callable[[_Downstream], None]] = None,
        on_response: Optional[Callable[[_Downstream, "NextResponse"], None]] = None,
    ) -> "NextResponse":
        response_started: asyncio.Future[tuple[int, Headers]] = (
            asyncio.get_running_loop().create_future()
        )
        body = PipeStream()
        downstream_scope, sync_scope = _prepare_downstream_scope(request._scope)
        downstream_receive = share_receive(request._receive)
        request._receive = downstream_receive

        async def send(message: Message) -> None:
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
                if body._eof:
                    raise RuntimeError("ASGI application sent body after response end.")
                chunk = message.get("body", b"")
                if chunk:
                    await body.push(chunk)
                if not message.get("more_body", False):
                    await body.push_eof()
            else:
                raise RuntimeError(
                    f"Unsupported ASGI response message type: {message['type']!r}."
                )

        async def run_app() -> None:
            try:
                await app(downstream_scope, downstream_receive, send)
            except asyncio.CancelledError as exc:
                if response_started.done() and not body._eof:
                    body.set_exception(exc)
                raise
            except Exception as exc:
                if not response_started.done():
                    response_started.set_exception(exc)
                elif not body._eof and not body._closed:
                    body.set_exception(exc)
                else:
                    raise
            except BaseException as exc:
                if not response_started.done():
                    response_started.set_exception(exc)
                elif not body._eof and not body._closed:
                    body.set_exception(exc)
                raise
            else:
                if not response_started.done():
                    response_started.set_exception(
                        RuntimeError(
                            "ASGI application returned without sending 'http.response.start'."
                        )
                    )
                elif not body._eof:
                    await body.push_eof()
            finally:
                try:
                    sync_scope()
                finally:
                    if not response_started.done():
                        response_started.cancel()

        task = asyncio.create_task(run_app())
        downstream = _Downstream(body, task)
        # Cancellation before run_app first runs skips its finally block.
        task.add_done_callback(lambda _: response_started.cancel())
        try:
            if on_start is not None:
                on_start(downstream)
            status_code, headers = await response_started
            response = cls(body, status_code, headers)
            response._downstream = downstream
            if on_response is not None:
                on_response(downstream, response)
            return response
        except BaseException:
            if not response_started.done():
                response_started.cancel()
            await downstream.aclose()
            raise


async def _aclose_all(
    downstreams: list[_Downstream], responses: list[NextResponse]
) -> None:
    for downstream in downstreams:
        downstream.cancel()
    for response in responses:
        response._cancel_downstream()
    outer_cancelled = False
    fatal_error: Optional[BaseException] = None
    for close in [
        *(downstream.aclose for downstream in downstreams),
        *(response.aclose for response in responses),
    ]:
        try:
            await close()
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
            receive = share_receive(receive)
            request = NextRequest(scope, receive, send)
            in_flight: list[_Downstream] = []
            next_responses: list[NextResponse] = []
            closing = False

            def on_response(downstream: _Downstream, response: NextResponse) -> None:
                in_flight.remove(downstream)
                if closing:
                    response._closed = True
                else:
                    next_responses.append(response)

            async def next_call(request: NextRequest) -> NextResponse:
                if closing:
                    raise RuntimeError(
                        "Cannot call next_call after middleware cleanup started."
                    )
                return await NextResponse._from_app(
                    app, request, on_start=in_flight.append, on_response=on_response
                )

            try:
                response = await handler(request, next_call)
                await response(scope, receive, send)
                closing = True
                # Aborting discarded producers may unblock drained producers.
                await _aclose_all(
                    list(in_flight),
                    [
                        next_response
                        for next_response in next_responses
                        if not next_response._body_complete
                    ],
                )
                for next_response in list(next_responses):
                    if next_response._body_complete:
                        await next_response.wait()
            except BaseException:
                closing = True
                await _aclose_all(list(in_flight), list(next_responses))
                raise

        return asgi

    return d
