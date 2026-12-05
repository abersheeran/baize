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

from ..datastructures import Headers, MutableHeaders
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
                with suppress(Exception):
                    self.close()
                raise
        try:
            return next(self._iterator)
        except StopIteration:
            self.close()
            raise
        except BaseException:
            with suppress(Exception):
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


_MISSING = object()


class _TrackedHeaders(MutableHeaders):
    __slots__ = ("_ops",)

    def __init__(self, headers: Headers) -> None:
        super().__init__(headers)
        self._ops: list[tuple[str, str, str]] = []

    def __setitem__(self, key: str, value: str) -> None:
        super().__setitem__(key, value)
        self._ops.append(("set", key.lower(), value))

    def __delitem__(self, key: str) -> None:
        super().__delitem__(key)
        self._ops.append(("del", key.lower(), ""))

    def pop(self, key: str, default: Any = _MISSING) -> Any:
        normalized = key.lower()
        if default is _MISSING and normalized not in self._dict:
            raise KeyError(key)
        value = self._dict.pop(normalized, default)
        self._ops.append(("del", normalized, ""))
        return value

    def append(self, key: str, value: str) -> None:
        current = self.get(key)
        MutableHeaders.__setitem__(
            self, key, value if current is None else f"{current}, {value}"
        )
        self._ops.append(("append", key.lower(), value))

    def setdefault(self, key: str, default: str = "") -> str:
        current = self.get(key)
        if current is None:
            MutableHeaders.__setitem__(self, key, default)
            current = default
        self._ops.append(("setdefault", key.lower(), default))
        return current

    def clear(self) -> None:
        self._dict.clear()
        self._ops[:] = [("clear", "", "")]

    def replay(self, raw_headers: Iterable[tuple[str, str]]) -> MutableHeaders:
        headers = MutableHeaders(raw_headers)
        for op, key, value in self._ops:
            if op == "set":
                headers[key] = value
            elif op == "del":
                headers.pop(key, None)
            elif op == "append":
                headers.append(key, value)
            elif op == "setdefault":
                headers.setdefault(key, value)
            elif op == "clear":
                headers.clear()
        return headers


class _StartResponse:
    def __init__(self) -> None:
        self.status_code = 200
        self.headers = Headers()
        self.started = False
        self.headers_sent = False
        self.pending: deque[bytes] = deque()
        self._response: Optional["NextResponse"] = None
        self._outer: Optional[StartResponse] = None
        self._tracked_headers: Optional[_TrackedHeaders] = None

    def bind(self, response: "NextResponse", start_response: StartResponse) -> None:
        self._response = response
        self._outer = start_response
        if response.headers is not self._tracked_headers:
            self._tracked_headers = None

    def write(self, data: bytes) -> None:
        self.headers_sent = True
        self.pending.append(data)

    def __call__(
        self,
        status: str,
        response_headers: Iterable[tuple[str, str]],
        exc_info: Optional[ExcInfo] = None,
    ) -> Callable[[bytes], None]:
        try:
            if exc_info is not None:
                if self.headers_sent:
                    raise exc_info[1].with_traceback(exc_info[2])
            elif self.started:
                raise AssertionError("Response already started")

            status_code = int(status.split(" ", 1)[0])
            if exc_info is not None and self._outer is not None:
                response = self._response
                assert response is not None
                prev_status, prev_headers = response.status_code, response.headers
                merged = prev_headers
                if self._tracked_headers is not None:
                    merged = self._tracked_headers.replay(response_headers)
                response.status_code = status_code
                response.headers = merged
                try:
                    self._outer(status, response.list_headers(as_bytes=False), exc_info)
                except BaseException:
                    response.status_code, response.headers = prev_status, prev_headers
                    raise
            else:
                self.headers = Headers(response_headers)
                self.status_code = status_code
                self.started = True
            return self.write
        finally:
            exc_info = None

    def drain(self) -> Iterator[bytes]:
        while self.pending:
            chunk = self.pending.popleft()
            if chunk:
                self.headers_sent = True
            yield chunk

    def stream(self, app_body: Iterator[bytes]) -> Iterator[bytes]:
        if self._outer is None:
            self.headers_sent = True
        yield from self.drain()
        for chunk in app_body:
            yield from self.drain()
            if chunk:
                self.headers_sent = True
            yield chunk
        yield from self.drain()


class NextResponse(StreamingResponse[bytes]):
    """
    This is a response object for middleware.
    """

    def __init__(
        self,
        iterable: Iterable[bytes],
        status_code: int = 200,
        headers: Optional[Mapping[str, str]] = None,
    ) -> None:
        super().__init__(iterable, status_code, headers)
        self._origin_iterable = iterable
        self._start: Optional[_StartResponse] = None
        self._iterator: Optional[Iterator[bytes]] = None
        self._closed = False

    def render_stream(self) -> Generator[bytes, None, None]:
        if self._closed or self._iterator is not None:
            return
        try:
            iterator = iter(self.iterable)
            self._iterator = iterator
            for chunk in iterator:
                if chunk and self._start is not None:
                    self._start.headers_sent = True
                yield chunk
                if self._closed:
                    break
        finally:
            self.close()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        iterables = (self._origin_iterable, self.iterable, self._iterator)
        with ExitStack() as stack:
            for index, iterable in enumerate(iterables):
                if any(iterable is later for later in iterables[index + 1 :]):
                    continue
                close = getattr(iterable, "close", None)
                if close is not None:
                    stack.callback(close)

    def __call__(
        self, environ: Environ, start_response: StartResponse
    ) -> Iterable[bytes]:
        try:
            start_response(
                StatusStringMapping[self.status_code], self.list_headers(as_bytes=False)
            )
            if self._start is not None:
                self._start.bind(self, start_response)
        except BaseException:
            with suppress(Exception):
                self.close()
            raise
        return _ClosingIterator(self.render_stream(), self.close)

    @classmethod
    def from_app(cls, app: WSGIApp, request: NextRequest) -> "NextResponse":
        """
        This is a helper method to convert a WSGI application into a NextResponse object.
        """
        start = _StartResponse()
        app_body = _ClosingIterator(app(request._environ, start))
        try:
            try:
                while not start.started:
                    chunk = next(app_body)
                    if start.started:
                        start.pending.append(chunk)
                    elif chunk:
                        raise RuntimeError(
                            "WSGI application yielded a non-empty chunk before calling 'start_response'."
                        )
            except StopIteration:
                if not start.started:
                    raise RuntimeError(
                        "WSGI application returned without calling 'start_response'."
                    ) from None

            response = cls(
                _ClosingIterator(start.stream(app_body), app_body.close),
                start.status_code,
                start.headers,
            )
            if type(response.headers) is MutableHeaders:
                tracked = _TrackedHeaders(start.headers)
                # Preserve changes made by a subclass before tracking was installed.
                for key in start.headers:
                    if key not in response.headers:
                        del tracked[key]
                for key, value in response.headers.items():
                    if tracked.get(key) != value:
                        tracked[key] = value
                response.headers = tracked
                start._tracked_headers = tracked
            response._start = start
            return response
        except BaseException:
            with suppress(Exception):
                app_body.close()
            raise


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
                with suppress(Exception):
                    next_responses.close()
                raise
            return _ClosingIterator(result, next_responses.close)

        return wsgi

    return d
