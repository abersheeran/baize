import functools
from collections import deque
from collections.abc import (
    Callable,
    Generator,
    Iterable,
    Iterator,
    Mapping,
    MutableMapping,
)
from contextlib import ExitStack, suppress
from typing import Any, Optional

from ..datastructures import Headers
from ..typing import Environ, ExcInfo, StartResponse, WSGIApp
from .requests import Request
from .responses import Response, StatusStringMapping, StreamingResponse


class NextRequest(Request, MutableMapping[str, Any]):
    def __setitem__(self, name: str, value: Any) -> None:
        self._environ[name] = value

    def __delitem__(self, name: str) -> None:
        del self._environ[name]

    def stream(self, chunk_size: int = 4096 * 16) -> Iterator[bytes]:
        raise RuntimeError("Cannot read request body in middleware.")


class _ClosingIterator(Iterator[bytes]):
    def __init__(
        self, iterable: Iterable[bytes], on_close: Optional[Callable[[], None]] = None
    ) -> None:
        self._iterable = iterable
        self._iterator: Optional[Iterator[bytes]] = None
        self._on_close = on_close
        self._closed = False

    def __iter__(self) -> "_ClosingIterator":
        return self

    def __next__(self) -> bytes:
        if self._closed:
            raise StopIteration
        if self._iterator is None:
            try:
                self._iterator = iter(self._iterable)
            except BaseException:
                with suppress(BaseException):
                    self.close()
                raise
        try:
            return next(self._iterator)
        except StopIteration:
            self.close()
            raise
        except BaseException:
            with suppress(BaseException):
                self.close()
            raise

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        with ExitStack() as stack:
            if self._on_close is not None:
                stack.callback(self._on_close)
            close_iterable = getattr(self._iterable, "close", None)
            if close_iterable is not None:
                stack.callback(close_iterable)
            if self._iterator is not self._iterable:
                close_iterator = getattr(self._iterator, "close", None)
                if close_iterator is not None:
                    stack.callback(close_iterator)


def ensure_next(iterable: Iterable[bytes]) -> _ClosingIterator:
    iterator = _ClosingIterator(iterable)
    try:
        first_chunk = next(iterator)
    except StopIteration:
        return iterator

    def stream() -> Iterator[bytes]:
        yield first_chunk
        yield from iterator

    return _ClosingIterator(stream(), iterator.close)


class NextResponse(StreamingResponse[bytes]):
    """
    This is a response object for middleware.
    """

    def __init__(
        self,
        iterable: Iterable[bytes],
        status_code: int = 200,
        headers: Optional[Mapping[str, str]] = None,
        *,
        _on_headers_sent: Optional[Callable[[], None]] = None,
    ) -> None:
        super().__init__(iterable, status_code, headers)
        self._origin_iterable = iterable
        self._on_headers_sent = _on_headers_sent
        self._stream: Optional[_ClosingIterator] = None
        self._closed = False

    def render_stream(self) -> Generator[bytes, None, None]:
        if self._closed:
            return
        if self._on_headers_sent is not None:
            self._on_headers_sent()
        self._stream = _ClosingIterator(self.iterable)
        try:
            yield from self._stream
        finally:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        iterables = [self._origin_iterable]
        seen: set[int] = set()
        if self._stream is not None:
            iterables.append(self._stream)
            seen.add(id(self._stream._iterable))
            seen.add(id(self._stream._iterator))
        iterables.append(self.iterable)
        with ExitStack() as stack:
            for iterable in iterables:
                if id(iterable) in seen:
                    continue
                seen.add(id(iterable))
                close = getattr(iterable, "close", None)
                if close is not None:
                    stack.callback(close)

    def __call__(
        self, environ: Environ, start_response: StartResponse
    ) -> Iterable[bytes]:
        if self._on_headers_sent is not None:
            self._on_headers_sent()
        try:
            start_response(
                StatusStringMapping[self.status_code], self.list_headers(as_bytes=False)
            )
        except BaseException:
            with suppress(BaseException):
                self.close()
            raise
        return _ClosingIterator(self.render_stream(), self.close)

    @classmethod
    def from_app(cls, app: WSGIApp, request: NextRequest) -> "NextResponse":
        """
        This is a helper method to convert a WSGI application into a NextResponse object.
        """
        status_code = 200
        headers: Headers = Headers()
        started = False
        headers_sent = False
        pending: deque[bytes] = deque()

        def mark_headers_sent() -> None:
            nonlocal headers_sent
            headers_sent = True

        def write(data: bytes) -> None:
            mark_headers_sent()
            pending.append(data)

        def start_response(
            status: str,
            response_headers: Iterable[tuple[str, str]],
            exc_info: Optional[ExcInfo] = None,
        ) -> Callable[[bytes], None]:
            nonlocal started, status_code, headers
            if exc_info is not None:
                try:
                    if headers_sent:
                        raise exc_info[1].with_traceback(exc_info[2])
                finally:
                    exc_info = None
            elif started:
                raise AssertionError("Response already started")
            started = True
            status_code = int(status.split(" ", 1)[0])
            headers = Headers(response_headers)
            return write

        app_body = _ClosingIterator(app(request._environ, start_response))
        try:
            while not started:
                chunk = next(app_body)
                if started:
                    pending.append(chunk)
                elif chunk:
                    raise RuntimeError(
                        "WSGI application yielded a non-empty chunk before calling 'start_response'."
                    )
        except StopIteration:
            if not started:
                raise RuntimeError(
                    "WSGI application returned without calling 'start_response'."
                ) from None
        except BaseException:
            with suppress(BaseException):
                app_body.close()
            raise

        def drain() -> Iterator[bytes]:
            while pending:
                yield pending.popleft()

        def stream() -> Iterator[bytes]:
            mark_headers_sent()
            yield from drain()
            for chunk in app_body:
                yield from drain()
                yield chunk
            yield from drain()

        return NextResponse(
            _ClosingIterator(stream(), app_body.close),
            status_code,
            headers,
            _on_headers_sent=mark_headers_sent,
        )


def middleware(
    handler: Callable[[NextRequest, Callable[[NextRequest], NextResponse]], Response],
) -> Callable[[WSGIApp], WSGIApp]:
    """
    This can turn a callable object into a middleware for WSGI application.

    ```python
    @middleware
    def m(request: NextRequest, next_call: Callable[[NextRequest], NextResponse]) -> Response:
        ...
        response = next_call(request)
        ...
        return response

    @m
    @request_response
    def v(request: Request) -> Response:
        ...

    # OR

    @m
    def wsgi(environ: Environ, start_response: StartResponse) -> Iterable[bytes]:
        ...
    ```
    """

    @functools.wraps(handler)
    def d(app: WSGIApp) -> WSGIApp:
        """
        This is the actual middleware.
        """

        @functools.wraps(app)
        def wsgi(environ: Environ, start_response: StartResponse) -> Iterable[bytes]:
            request = NextRequest(environ, start_response)
            next_responses = ExitStack()

            def next_call(request: NextRequest) -> NextResponse:
                next_response = NextResponse.from_app(app, request)
                next_responses.callback(next_response.close)
                return next_response

            try:
                response = handler(request, next_call)
                result = response(environ, start_response)
            except BaseException:
                with suppress(BaseException):
                    next_responses.close()
                raise
            return _ClosingIterator(result, next_responses.close)

        return wsgi

    return d
