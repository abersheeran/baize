# WSGI (Web Server Gateway Interface)

## HTTPConnection

```{eval-rst}
.. autoclass:: baize.wsgi.HTTPConnection
   :members:
   :inherited-members:
```

## Request

```{eval-rst}
.. autoclass:: baize.wsgi.Request
   :members:
   :undoc-members:
```

## Response

```{eval-rst}
.. autoclass:: baize.wsgi.Response
   :members:
```

## SmallResponse

```{eval-rst}
.. autoclass:: baize.wsgi.SmallResponse
   :show-inheritance:
   :members:
```

## PlainTextResponse

```{eval-rst}
.. autoclass:: baize.wsgi.PlainTextResponse
   :show-inheritance:
   :members:
```

## HTMLResponse

```{eval-rst}
.. autoclass:: baize.wsgi.HTMLResponse
   :show-inheritance:
```

## JSONResponse

```{eval-rst}
.. autoclass:: baize.wsgi.JSONResponse
   :show-inheritance:
```

## RedirectResponse

```{eval-rst}
.. autoclass:: baize.wsgi.RedirectResponse
   :show-inheritance:
```

## StreamResponse

```{eval-rst}
.. autoclass:: baize.wsgi.StreamResponse
   :show-inheritance:
```

## FileResponse

```{eval-rst}
.. autoclass:: baize.wsgi.FileResponse
   :show-inheritance:
```

## SendEventResponse

```{eval-rst}
.. autoclass:: baize.wsgi.SendEventResponse
   :show-inheritance:
```

## Router

```{eval-rst}
.. autoclass:: baize.wsgi.Router
   :members:
   :inherited-members:
```

Use `{}` to mark path parameters, the format is `{name[:type]}`. If type is not explicitly specified, it defaults to `str`.

The built-in types are `str`, `int`, `decimal`, `uuid`, `date`, `any`. Among them, `str` can match all strings except `/`, and `any` can match all strings.

If the built-in types are not enough, then you only need to write a class that inherits `baize.routing.Convertor` and register it in `baize.routing.CONVERTOR_TYPES`.

## Subpaths

```{eval-rst}
.. autoclass:: baize.wsgi.Subpaths
```

## Hosts

```{eval-rst}
.. autoclass:: baize.wsgi.Hosts
```

## Shortcut functions

### request_response

```{eval-rst}
.. autofunction:: baize.wsgi.request_response
```

### decorator

```{eval-rst}
.. autofunction:: baize.wsgi.decorator
```

### middleware

```{eval-rst}
.. autofunction:: baize.wsgi.middleware
```

By default, `@middleware` preserves repeated response headers (such as multiple `Set-Cookie` headers; access all values via `headers.getlist(...)` or `headers.multi_items()`) and streams iterator-based downstream WSGI responses incrementally. If a custom `Headers` / `MutableHeaders` subclass overrides `items()` (or `__getitem__()`), Baize respects its explicit output verbatim without bypassing inherited `items()` filters or re-expanding omitted `Set-Cookie` entries; override `multi_items()` (or `getlist()` / `__iter__()` without overriding `items()` or `__getitem__()`) to customize multi-value header output (on third-party header containers whose `items()` does not delegate to `__iter__()` / `__getitem__()`, derived classes should override `items()` or `multi_items()` consistently rather than mixing separate read-hook overrides across MRO layers). However, on this default path, synchronous `start_response(...)` `write()` calls made before the downstream application returns are still buffered in memory before the response iterable starts (without incremental delivery or per-chunk backpressure).

### stream_write

```{eval-rst}
.. autofunction:: baize.wsgi.stream_write
```

If you wrap a legacy WSGI application that continuously pushes data through the `write()` callable returned by `start_response` before returning from `app(environ, start_response)`, explicitly opt in with `stream_write`:

```python
from baize.wsgi import middleware, stream_write


def legacy_write_app(environ, start_response):
    write = start_response("200 OK", [("Content-Type", "text/plain")])
    for i in range(100):
        write(f"chunk-{i}\n".encode())
    return []


@middleware
def add_header(request, next_call):
    response = next_call(request)
    response.headers["X-Proxied"] = "1"
    return response


app = add_header(stream_write(legacy_write_app))
```

Keep the following behavior differences, boundaries, and leak risks in mind when opting into `stream_write`:

- **Explicit opt-in**: `@middleware` does not apply `stream_write` automatically; without it, synchronous `write()` output before `app` returns remains buffered in memory.
- **Per-request daemon worker thread with synchronous handoff**: Each request runs the wrapped `app` on a dedicated daemon worker thread using synchronous turn-taking handoff — each `write()` or yielded chunk pauses the worker until the caller consumes the chunk and requests the next one (or closes the iterable).
- **`threading.local`, thread-affine objects, and `ContextVar`**: Thread-local state (`threading.local`) and thread-affine objects (such as a default `sqlite3.Connection` or thread-bound database session) cannot be shared between the request thread and the worker thread. The caller's `contextvars.Context` is copied into the worker thread at invocation time: `ContextVar` reads observe caller values, while `ContextVar` updates inside `app` do not propagate back to the caller and calling `ContextVar.reset(outer_token)` raises `ValueError`.
- **`wsgi.file_wrapper`**: `stream_write` exposes response data as a Python iterator (and `NextResponse.from_app` / `@middleware` removes `wsgi.file_wrapper` from the downstream `environ`), so server-level `sendfile` via `wsgi.file_wrapper` is not used.
- **`close_timeout`, thread/resource leak risk, and shallow `dict(environ)` sharing**:
  - With the default `close_timeout=None`, synchronous turn-taking handoff ensures the worker and request thread never run concurrently across `start_response()`, middleware, `write()`, or iteration, and `close()` wakes blocked `write()` / pull points and waits for the worker thread to exit. Thus `environ` is passed directly without concurrent access and `environ` mutations remain visible to the caller. If the wrapped `app` is blocked in non-`write()` I/O or sleep, `close()` blocks the request thread until that operation finishes.
  - With a finite `close_timeout`, if the wrapped `app` is blocked in non-`write()` I/O or sleep, `close()` returns after the timeout while the **daemon worker thread remains alive (leaked)** until it finishes or next calls `write()`. A detached worker can continue holding open connections/file handles, consuming memory/threads under repeated disconnects, or performing side effects after the HTTP request has ended.
  - Whenever `close_timeout is not None`, `stream_write` passes a **shallow copy** `dict(environ)` with `wsgi.multithread = True` to the worker regardless of the server's original `wsgi.multithread` value. Top-level `environ` key updates inside `app` (such as setting `REMOTE_USER`) do not propagate back to the caller's `environ`, and applications must not assume single-threaded mutual exclusion after timeout. **Because the copy is shallow, nested mutable objects stored in `environ` — including `wsgi.input`, `wsgi.errors`, and any custom mutable mappings/lists/sessions placed in `environ` — remain shared with the request thread** and may be read or mutated concurrently (or race with server cleanup) if `close()` times out before the worker exits.
- **Empty `write(b"")` header flush timing**: Under PEP 3333, iterator-based WSGI servers such as Waitress defer transmitting response headers until the first non-empty yielded chunk (or iterator completion). Because `stream_write` and `@middleware` yield chunks through an iterator, calling `write(b"")` cannot force immediate header transmission on those servers; legacy apps that rely on `write(b"")` flushing headers before waiting for client activity will stall.
- **Leading `b""` yields before `start_response()`**: Standalone `stream_write(app)` hands off leading `b""` chunks yielded before `start_response()` so the caller can make progress before pulling the next chunk (while still rejecting non-empty chunks or EOF before `start_response()`). However, because Baize's synchronous `@middleware` / `NextResponse.from_app()` must populate `NextResponse.status_code` and `NextResponse.headers` before `next_call(request)` returns, it eagerly advances past leading `b""` chunks until `start_response()` is called. Apps that yield finite `b""` chunks work under `@middleware`, whereas apps that block waiting for the outer WSGI caller to observe `b""` before calling `start_response()` are a known synchronous boundary of `@middleware` / `NextResponse.from_app()`.

## Files

```{eval-rst}
.. autoclass:: baize.wsgi.Files
```

## Pages

```{eval-rst}
.. autoclass:: baize.wsgi.Pages
```
