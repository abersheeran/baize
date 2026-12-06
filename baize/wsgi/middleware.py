import contextvars
import functools
import threading
import types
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
from typing import Any, Optional, Union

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
        if default is _MISSING:
            if normalized not in self._dict:
                raise KeyError(key)
            value = self._dict.pop(normalized)[-1]
        else:
            values = self._dict.pop(normalized, None)
            value = default if values is None else values[-1]
        self._ops.append(("del", normalized, ""))
        return value

    def append(self, key: str, value: str) -> None:
        ops_len = len(self._ops)
        super().append(key, value)
        del self._ops[ops_len:]
        self._ops.append(("append", key.lower(), value))

    def setdefault(self, key: str, default: str = "") -> str:
        current = self.get(key)
        if current is None:
            MutableHeaders.__setitem__(self, key, default)
            current = default
        self._ops.append(("setdefault", key.lower(), default))
        return current

    def clear(self) -> None:
        super().clear()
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
        headers: Optional[Union[Mapping[str, str], Iterable[tuple[str, str]]]] = None,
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
                for key in response.headers:
                    values = response.headers.getlist(key)
                    if tracked.getlist(key) != values:
                        tracked[key] = values[0]
                        for value in values[1:]:
                            tracked.append(key, value)
                response.headers = tracked
                start._tracked_headers = tracked
            response._start = start
            return response
        except BaseException:
            with suppress(Exception):
                app_body.close()
            raise


class _StreamClosed(BaseException):
    pass


class _SyncPipe:
    """Bounded 1-slot handoff channel between a WSGI worker thread and request thread."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._slot: Any = _MISSING
        self._reply: Any = _MISSING
        self._demand = False
        self._closed = False
        self._aborted = False
        self._done = False

    def put_and_wait(self, item: Any) -> None:
        with self._cond:
            while self._slot is not _MISSING and not self._closed:
                self._cond.wait()
            if self._closed:
                self._aborted = True
                raise _StreamClosed
            self._slot = item
            self._demand = False
            self._cond.notify_all()
            while not self._demand and not self._closed:
                self._cond.wait()
            if self._closed:
                self._aborted = True
                raise _StreamClosed
            self._demand = False

    def rpc(self, item: Any) -> Any:
        with self._cond:
            while self._slot is not _MISSING and not self._closed:
                self._cond.wait()
            if self._closed:
                self._aborted = True
                raise _StreamClosed
            self._reply = _MISSING
            self._slot = item
            self._cond.notify_all()
            while self._reply is _MISSING and not self._closed:
                self._cond.wait()
            if self._closed:
                self._aborted = True
                raise _StreamClosed
            reply = self._reply
            self._reply = _MISSING
            return reply

    def reply(self, value: Any) -> None:
        with self._cond:
            self._reply = value
            self._cond.notify_all()

    def finish(self, item: Any) -> None:
        with self._cond:
            while self._slot is not _MISSING and not self._closed:
                self._cond.wait()
            if not self._closed:
                self._slot = item
            self._done = True
            self._cond.notify_all()

    def mark_done(self) -> None:
        with self._cond:
            self._done = True
            self._cond.notify_all()

    def take(self, *, request_next: bool = True) -> Any:
        with self._cond:
            if (
                request_next
                and self._slot is _MISSING
                and not self._closed
                and not self._done
            ):
                self._demand = True
                self._cond.notify_all()
            while self._slot is _MISSING and not self._closed and not self._done:
                self._cond.wait()
            if self._slot is not _MISSING:
                item = self._slot
                self._slot = _MISSING
                self._cond.notify_all()
                return item
            return None

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._slot = _MISSING
            self._cond.notify_all()

    def is_closed(self) -> bool:
        with self._cond:
            return self._closed


def stream_write(app: WSGIApp, *, close_timeout: Optional[float] = None) -> WSGIApp:
    """
    Opt-in WSGI adapter that converts an imperative `start_response(...)` `write()`
    application into a synchronous-handoff streaming iterator app.

    Use this to wrap legacy WSGI applications that continuously call `write()` before
    returning from `app(environ, start_response)` so stacked `@middleware` layers can
    inspect/modify headers and stream incrementally without unbounded buffering.

    Trade-offs and PEP 3333 boundaries:
    - The wrapped `app` runs on a dedicated worker thread using synchronous turn-taking
      handoff: each `write()` or yielded chunk pauses the worker until the consumer
      requests the next chunk (or closes the iterable). `threading.local` and
      thread-affine objects (such as default `sqlite3.Connection`) cannot be shared
      from the request thread, and `ContextVar` updates inside `app` do not flow
      back to the caller.
    - Calling `write(b"")` cannot force header transmission on PEP 3333-compliant
      downstream WSGI servers (such as Waitress) that defer headers until the first
      non-empty yielded chunk.
    - Standalone `stream_write(app)` forwards leading empty `b""` chunks yielded
      before `start_response()` so the caller can make progress before pulling the
      next chunk (while still rejecting non-empty chunks or EOF before
      `start_response()`). However, when wrapped by Baize's synchronous
      `@middleware` / `NextResponse.from_app()`, `next_call(request)` must populate
      `NextResponse.status_code` and `NextResponse.headers` before returning an
      iterable to the outer WSGI caller, so `@middleware` eagerly consumes leading
      `b""` chunks until `start_response()` is called and cannot transparently
      satisfy apps that wait for the outer caller to observe `b""` before calling
      `start_response()`.
    - Callers must close the returned body iterable (per PEP 3333). On `close()`,
      blocked `write()` or pull points wake immediately; if `app` is blocked in
      non-`write()` I/O or sleep, `close()` waits up to `close_timeout` seconds.
      With `close_timeout=None` (default), synchronous turn-taking and joining the
      worker on `close()` ensure the worker and request thread never run concurrently
      or access `environ` concurrently (blocking `close()` if `app` is stuck in
      non-`write()` I/O or sleep). With a finite `close_timeout`, `close()` unblocks
      the request thread after the timeout while the daemon worker remains alive
      (leaking the thread and any open resources it holds) until it finishes or next
      calls `write()`. In that mode, `stream_write` always passes a shallow
      `dict(environ)` snapshot with `wsgi.multithread = True` to the worker: top-level
      `environ` mutations by `app` (such as `REMOTE_USER`) do not propagate back to
      the caller's `environ`, while nested mutable objects stored in `environ`
      (including `wsgi.input`, `wsgi.errors`, and custom mutable values) remain shared
      and may be accessed concurrently after timeout.
    """

    @functools.wraps(app)
    def wsgi(environ: Environ, start_response: StartResponse) -> Iterable[bytes]:
        pipe = _SyncPipe()
        close_error: list[BaseException] = []
        start_succeeded = False
        handed_off = False
        headers_sent = False
        worker_environ = environ
        if close_timeout is not None:
            worker_environ = dict(environ)
            worker_environ["wsgi.multithread"] = True

        def write(data: bytes) -> None:
            nonlocal headers_sent, handed_off
            headers_sent = True
            handed_off = True
            pipe.put_and_wait(("chunk", data))

        def inner_start(
            status: str,
            response_headers: Iterable[tuple[str, str]],
            exc_info: Optional[ExcInfo] = None,
        ) -> Callable[[bytes], None]:
            nonlocal start_succeeded
            try:
                if start_succeeded and exc_info is None:
                    raise AssertionError("Response already started")
                if headers_sent and exc_info is not None:
                    raise exc_info[1].with_traceback(exc_info[2])
                err = pipe.rpc(("start", status, list(response_headers), exc_info))
                if err is not None:
                    raise err
                start_succeeded = True
                return write
            finally:
                exc_info = None

        ctx = contextvars.copy_context()

        def worker() -> None:
            nonlocal headers_sent, handed_off
            app_iter: Optional[Iterable[bytes]] = None
            iterator: Optional[Iterator[bytes]] = None
            app_iter_closed = False

            def close_app_iter(*, suppress_errors: bool) -> None:
                nonlocal app_iter_closed
                if app_iter_closed:
                    return
                app_iter_closed = True

                def invoke_close(close: Callable[[], Any]) -> None:
                    try:
                        close()
                    except _StreamClosed:
                        pass

                with ExitStack() as stack:
                    close_iterable = getattr(app_iter, "close", None)
                    if close_iterable is not None:
                        stack.callback(invoke_close, close_iterable)
                    if iterator is not app_iter:
                        close_iterator = getattr(iterator, "close", None)
                        if close_iterator is not None:
                            stack.callback(invoke_close, close_iterator)
                    if suppress_errors:
                        try:
                            stack.close()
                        except Exception:
                            pass

            try:
                if pipe.is_closed():
                    return
                app_iter = app(worker_environ, inner_start)
                iterator = iter(app_iter)
                exhausted = False
                if not start_succeeded:
                    try:
                        chunk = next(iterator)
                    except StopIteration:
                        if not start_succeeded:
                            raise RuntimeError(
                                "WSGI application returned without calling 'start_response'."
                            )
                        exhausted = True
                    else:
                        if chunk and not start_succeeded:
                            raise RuntimeError(
                                "WSGI application yielded a non-empty chunk before calling 'start_response'."
                            )
                        if chunk:
                            headers_sent = True
                        handed_off = True
                        pipe.put_and_wait(("chunk", chunk))
                if not handed_off:
                    handed_off = True
                    pipe.put_and_wait(("ready",))
                if not exhausted:
                    while True:
                        try:
                            chunk = next(iterator)
                        except StopIteration:
                            if not start_succeeded:
                                raise RuntimeError(
                                    "WSGI application returned without calling 'start_response'."
                                )
                            break
                        if chunk and not start_succeeded:
                            raise RuntimeError(
                                "WSGI application yielded a non-empty chunk before calling 'start_response'."
                            )
                        if chunk:
                            headers_sent = True
                        pipe.put_and_wait(("chunk", chunk))
                close_app_iter(suppress_errors=False)
                pipe.finish(("eof",))
            except _StreamClosed:
                try:
                    close_app_iter(suppress_errors=False)
                except BaseException as exc:
                    close_error.append(exc)
            except BaseException as exc:
                if pipe._aborted:
                    close_error.append(exc)
                    try:
                        close_app_iter(suppress_errors=True)
                    except BaseException:
                        pass
                else:
                    terminal_exc: BaseException = exc
                    try:
                        close_app_iter(suppress_errors=True)
                    except BaseException as close_exc:
                        terminal_exc = close_exc
                    pipe.finish(("error", terminal_exc))
            finally:
                pipe.mark_done()

        def handle_start(
            status: str, headers: list[tuple[str, str]], exc_info: Optional[ExcInfo]
        ) -> None:
            err: Optional[BaseException] = None
            orig_tb: Optional[types.TracebackType] = None
            orig_ctx: Optional[BaseException] = None
            try:
                if (
                    exc_info is not None
                    and len(exc_info) == 3
                    and isinstance(exc_info[1], BaseException)
                    and (
                        exc_info[2] is None
                        or isinstance(exc_info[2], types.TracebackType)
                    )
                ):
                    err = exc_info[1]
                    orig_tb = err.__traceback__
                    orig_ctx = err.__context__
                    try:
                        try:
                            raise err.with_traceback(exc_info[2])
                        except BaseException:
                            err.__context__ = orig_ctx
                            start_response(status, headers, exc_info)
                    except BaseException as exc:
                        if exc is err:
                            exc.with_traceback(exc_info[2])
                        else:
                            err.with_traceback(orig_tb)
                        pipe.reply(exc)
                    else:
                        err.with_traceback(orig_tb)
                        pipe.reply(None)
                else:
                    start_response(status, headers, exc_info)
                    pipe.reply(None)
            except BaseException as exc:
                pipe.reply(exc)
            finally:
                exc_info = None
                err = None
                orig_tb = None
                orig_ctx = None

        thread = threading.Thread(
            target=ctx.run, args=(worker,), name="baize-stream-write", daemon=True
        )
        prefetched: Any = _MISSING
        try:
            thread.start()
            while True:
                item = pipe.take(request_next=False)
                if item is None:
                    raise RuntimeError(
                        "WSGI application returned without calling 'start_response'."
                    )
                kind = item[0]
                if kind == "start":
                    _, status, headers, exc_info = item
                    item = None
                    try:
                        handle_start(status, headers, exc_info)
                    finally:
                        exc_info = None
                elif kind == "chunk":
                    prefetched = item[1]
                    break
                elif kind == "ready":
                    break
                elif kind == "error":
                    raise item[1]
        except BaseException:
            pipe.close()
            if thread.is_alive():
                thread.join(timeout=close_timeout)
            raise

        class _StreamBody(Iterator[bytes]):
            def __init__(self, first_chunk: Any) -> None:
                self._closed = False
                self._prefetched = first_chunk

            def __iter__(self) -> "_StreamBody":
                return self

            def __next__(self) -> bytes:
                if self._closed:
                    raise StopIteration
                if self._prefetched is not _MISSING:
                    chunk = self._prefetched
                    self._prefetched = _MISSING
                    return chunk
                request_next = True
                while True:
                    item = pipe.take(request_next=request_next)
                    request_next = False
                    if item is None:
                        self.close()
                        raise StopIteration
                    kind = item[0]
                    if kind == "chunk":
                        return item[1]
                    if kind == "start":
                        _, status, headers, exc_info = item
                        item = None
                        try:
                            handle_start(status, headers, exc_info)
                        finally:
                            exc_info = None
                    elif kind == "error":
                        exc = item[1]
                        self.close()
                        if isinstance(exc, StopIteration):
                            raise RuntimeError(
                                "WSGI application raised StopIteration"
                            ) from exc
                        raise exc
                    elif kind == "eof":
                        self.close()
                        raise StopIteration

            def close(self) -> None:
                if self._closed:
                    return
                self._closed = True
                pipe.close()
                thread.join(timeout=close_timeout)
                if not thread.is_alive() and close_error:
                    raise close_error[0]

            def __del__(self) -> None:
                if not self._closed:
                    pipe.close()

        return _StreamBody(prefetched)

    return wsgi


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
