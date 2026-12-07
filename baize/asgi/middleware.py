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


def _prepare_downstream_scope(
    scope: Scope,
) -> tuple[Scope, Optional[Callable[[], None]]]:
    extensions = scope.get("extensions")
    if not isinstance(extensions, Mapping) or not any(
        isinstance(key, str) and key.startswith("http.response.") for key in extensions
    ):
        return scope, None

    downstream = {
        **scope,
        "extensions": {
            key: value
            for key, value in extensions.items()
            if not (isinstance(key, str) and key.startswith("http.response."))
        },
    }
    baseline = dict(downstream)

    def sync_scope() -> None:
        nonlocal baseline
        for key in baseline.keys() - downstream.keys():
            if key != "extensions":
                scope.pop(key, None)
        for key, value in downstream.items():
            if key != "extensions" and (
                key not in baseline or baseline[key] is not value
            ):
                scope[key] = value
        baseline = dict(downstream)

    return downstream, sync_scope


def _pick_error(current: Optional[BaseException], exc: BaseException) -> BaseException:
    def rank(err: BaseException) -> int:
        if isinstance(err, Exception):
            return 0
        return 1 if isinstance(err, asyncio.CancelledError) else 2

    return exc if current is None or rank(exc) > rank(current) else current


async def _cancel_and_wait(task: "asyncio.Task[Any]") -> None:
    if not task.done():
        task.cancel()
    cancelled = False
    while not task.done():
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            cancelled = True
            task.cancel()
    if not task.cancelled():
        exc = task.exception()
        if exc is not None and not isinstance(exc, Exception):
            raise exc
    if cancelled:
        raise asyncio.CancelledError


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
        self._pipe: Optional[PipeStream] = None
        self._task: Optional["asyncio.Task[None]"] = None
        self._stream_iterator: Optional[AsyncIterator[bytes]] = None
        self._closed = False
        self._closed_iterables: list[object] = []

    @property
    def _body_complete(self) -> bool:
        return self._pipe is not None and self._pipe._drained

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
            elif self._task is not None and not self._body_complete:
                await self._aclose(suppress_errors=False)
            else:
                await self._close_iterables(suppress_errors=False)

    def _cancel_task(self) -> None:
        if self._pipe is not None and not self._pipe._closed:
            self._pipe.close()
        if self._task is not None and not self._task.done():
            self._task.cancel()

    async def _close_task(self) -> None:
        self._cancel_task()
        task, self._task = self._task, None
        if task is not None:
            await _cancel_and_wait(task)

    async def _close_iterables(self, *, suppress_errors: bool) -> None:
        error: Optional[BaseException] = None
        for iterable in (self._stream_iterator, self.iterable, self._origin_iterable):
            if (
                iterable is None
                or isinstance(iterable, PipeStream)
                or any(iterable is closed for closed in self._closed_iterables)
            ):
                continue
            close = getattr(iterable, "aclose", None)
            if close is None:
                continue
            self._closed_iterables.append(iterable)
            try:
                await close()
            except Exception as exc:
                if not suppress_errors and error is None:
                    error = exc
            except BaseException as exc:
                error = _pick_error(error, exc)
        if error is not None:
            raise error

    async def aclose(self) -> None:
        await self._aclose(suppress_errors=True)

    async def _aclose(self, *, suppress_errors: bool) -> None:
        self._closed = True
        error: Optional[BaseException] = None
        try:
            await self._close_task()
        except BaseException as exc:
            error = exc
        try:
            await self._close_iterables(suppress_errors=suppress_errors)
        except BaseException as exc:
            error = _pick_error(error, exc)
        if error is not None:
            raise error

    async def wait(self) -> None:
        """Wait for the downstream application after consuming the response body."""
        task = self._task
        if task is None:
            return
        if not task.done():
            try:
                await asyncio.wait({task})
            except asyncio.CancelledError:
                await self.aclose()
                raise
        self._task = None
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
        downstream_scope, sync_scope = _prepare_downstream_scope(request._scope)
        downstream_receive = share_receive(request._receive)
        request._receive = downstream_receive

        async def send(message: Message) -> None:
            if message["type"] == "http.response.start":
                if response_started.done():
                    raise RuntimeError("ASGI application started the response twice.")
                headers = Headers(
                    [
                        (k.decode("latin-1"), v.decode("latin-1"))
                        for k, v in message.get("headers", [])
                    ]
                )
                if sync_scope is not None:
                    sync_scope()
                response_started.set_result((message["status"], headers))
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
            except BaseException as exc:
                if not response_started.done():
                    if not isinstance(exc, asyncio.CancelledError):
                        response_started.set_exception(exc)
                    if isinstance(exc, Exception):
                        return
                elif not body._eof and not body._closed:
                    body.set_exception(exc)
                    if isinstance(exc, Exception):
                        return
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
                    if sync_scope is not None:
                        sync_scope()
                finally:
                    if not response_started.done():
                        response_started.cancel()

        task = asyncio.create_task(run_app())
        task.add_done_callback(lambda _: response_started.cancel())
        try:
            status_code, headers = await response_started
            response = cls(body, status_code, headers)
            response._pipe = body
            response._task = task
            return response
        except BaseException:
            if not response_started.done():
                response_started.cancel()
            body.close()
            await _cancel_and_wait(task)
            raise


async def _aclose_responses(
    responses: list[NextResponse],
    in_flight: Iterable["asyncio.Task[Any]"] = (),
) -> None:
    current = asyncio.current_task()
    pending = [task for task in in_flight if task is not current]
    for task in pending:
        task.cancel()
    for response in responses:
        response._cancel_task()
    error: Optional[BaseException] = None
    for task in pending:
        try:
            await _cancel_and_wait(task)
        except BaseException as exc:
            error = _pick_error(error, exc)
    for response in responses:
        try:
            await response.aclose()
        except BaseException as exc:
            error = _pick_error(error, exc)
    if error is not None:
        raise error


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
            next_responses: list[NextResponse] = []
            in_flight: set["asyncio.Task[Any]"] = set()
            closed = False

            async def next_call(request: NextRequest) -> NextResponse:
                if closed:
                    raise RuntimeError(
                        "Cannot call next_call after middleware cleanup started."
                    )
                caller = asyncio.current_task()
                if caller is not None:
                    in_flight.add(caller)
                try:
                    response = await NextResponse.from_app(app, request)
                    if closed:
                        await response.aclose()
                        raise RuntimeError(
                            "Cannot call next_call after middleware cleanup started."
                        )
                    next_responses.append(response)
                    return response
                finally:
                    if caller is not None:
                        in_flight.discard(caller)

            try:
                response = await handler(request, next_call)
                await response(scope, receive, send)
                closed = True
                await _aclose_responses(
                    [r for r in next_responses if not r._body_complete],
                    in_flight,
                )
                for next_response in next_responses:
                    if next_response._body_complete:
                        await next_response.wait()
            except BaseException:
                closed = True
                await _aclose_responses(next_responses, in_flight)
                raise

        return asgi

    return d
