# WSGI (Web Server Gateway Interface)

BáiZé targets WSGI 1.0 as specified in PEP 3333.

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

`@middleware` preserves repeated `Set-Cookie` headers (access all values via `headers.getlist(...)` or `headers.multi_items()`) and streams iterator-based downstream WSGI responses incrementally. On this default path, synchronous `start_response(...)` `write()` calls made before the wrapped app returns are buffered in memory before the iterable starts.

### stream_write

```{eval-rst}
.. autofunction:: baize.wsgi.stream_write
```

For legacy WSGI apps that continuously call `write()` before returning, opt in explicitly with `stream_write`:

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

Boundaries to keep in mind:

- **Worker thread & context**: Runs the wrapped `app` on a per-request daemon worker thread with synchronous turn-taking handoff. `threading.local` and thread-affine objects (e.g. default `sqlite3.Connection`) are not shared from the request thread; `ContextVar` values are copied in, and updates inside `app` do not propagate back.
- **`close_timeout` & `environ` sharing**: With `close_timeout=None` (default), `environ` is passed directly and `close()` waits for the worker to exit (blocking if `app` is stuck in non-`write()` I/O). With a finite `close_timeout`, `stream_write` passes a shallow `dict(environ)` with `wsgi.multithread = True` (top-level mutations do not flow back, while nested mutable values like `wsgi.input` remain shared), and `close()` returns after the timeout even if the daemon worker is still running.
- **Empty chunks & header flush**: Iterator-based WSGI servers defer headers on `write(b"")` until the first non-empty chunk; `@middleware` eagerly advances leading `b""` chunks before `start_response()`.

## Files

```{eval-rst}
.. autoclass:: baize.wsgi.Files
```

## Pages

```{eval-rst}
.. autoclass:: baize.wsgi.Pages
```
