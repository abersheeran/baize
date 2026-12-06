# ASGI (Asynchronous Server Gateway Interface)

## HTTPConnection

```{eval-rst}
.. autoclass:: baize.asgi.HTTPConnection
   :members:
   :inherited-members:
```

## Request

```{eval-rst}
.. autoclass:: baize.asgi.Request
   :members:
   :undoc-members:
```

## Response

```{eval-rst}
.. autoclass:: baize.asgi.Response
   :members:
```

## SmallResponse

```{eval-rst}
.. autoclass:: baize.asgi.SmallResponse
   :show-inheritance:
   :members:
```

## PlainTextResponse

```{eval-rst}
.. autoclass:: baize.asgi.PlainTextResponse
   :show-inheritance:
   :members:
```

## HTMLResponse

```{eval-rst}
.. autoclass:: baize.asgi.HTMLResponse
   :show-inheritance:
```

## JSONResponse

```{eval-rst}
.. autoclass:: baize.asgi.JSONResponse
   :show-inheritance:
```

## RedirectResponse

```{eval-rst}
.. autoclass:: baize.asgi.RedirectResponse
   :show-inheritance:
```

## StreamResponse

```{eval-rst}
.. autoclass:: baize.asgi.StreamResponse
   :show-inheritance:
```

## FileResponse

```{eval-rst}
.. autoclass:: baize.asgi.FileResponse
   :show-inheritance:
```

## SendEventResponse

```{eval-rst}
.. autoclass:: baize.asgi.SendEventResponse
   :show-inheritance:
```

## NextResponse

```{eval-rst}
.. autoclass:: baize.asgi.NextResponse
   :show-inheritance:
   :members:
```

## WebSocket

```{eval-rst}
.. autoclass:: baize.asgi.WebSocket
   :members:
```

## WebsocketDenialResponse

```{eval-rst}
.. autoclass:: baize.asgi.WebsocketDenialResponse
   :members:
```

## Router

```{eval-rst}
.. autoclass:: baize.asgi.Router
   :members:
   :inherited-members:
```

Use `{}` to mark path parameters, the format is `{name[:type]}`. If type is not explicitly specified, it defaults to `str`.

The built-in types are `str`, `int`, `decimal`, `uuid`, `date`, `any`. Among them, `str` can match all strings except `/`, and `any` can match all strings.

If the built-in types are not enough, then you only need to write a class that inherits `baize.routing.Convertor` and register it in `baize.routing.CONVERTOR_TYPES`.

## Subpaths

```{eval-rst}
.. autoclass:: baize.asgi.Subpaths
```

## Hosts

```{eval-rst}
.. autoclass:: baize.asgi.Hosts
```

## Shortcut functions

### request_response

```{eval-rst}
.. autofunction:: baize.asgi.request_response
```

### decorator

```{eval-rst}
.. autofunction:: baize.asgi.decorator
```

### share_receive

```{eval-rst}
.. autofunction:: baize.asgi.share_receive
```

### middleware

```{eval-rst}
.. autofunction:: baize.asgi.middleware
```

`@request_response`, `@middleware`, and `NextResponse.from_app()` preserve repeated response headers (such as multiple `Set-Cookie` headers; access all values via `headers.getlist(...)` or `headers.multi_items()`), stream responses incrementally, and automatically wrap `receive` with `share_receive(receive)` so request body readers (`Request`, including non-consuming `Request.is_disconnected()`) and disconnect listeners (`StreamResponse`, `SendEventResponse`) share the same bounded per-request coordinator without racing or dropping uploaded `http.request` frames (including empty `more_body=True` frames). Keep these semantics and boundaries in mind:

- **Custom `Headers` / `MutableHeaders` subclasses**: Standard `Headers` and `MutableHeaders` emit all repeated `Set-Cookie` values via `multi_items()`. If a subclass overrides `items()` (or `__getitem__()`), Baize respects its explicit output verbatim without bypassing inherited `items()` filters or re-expanding omitted `Set-Cookie` entries; override `multi_items()` (or `getlist()` / `__iter__()` without overriding `items()` or `__getitem__()`) to customize multi-value header output. On third-party header containers whose `items()` does not delegate to `__iter__()` / `__getitem__()`, derived classes should override `items()` or `multi_items()` consistently rather than mixing separate read-hook overrides across MRO layers.
- **Streaming disconnect semantics and ASGI 2.3 boundaries**: `StreamResponse`, `SendEventResponse`, and `NextResponse` iterate `render_stream()` directly in the caller's `asyncio.Task` and `contextvars.Context`, preserving standard in-task `ContextVar`, `task.cancel()`, `asyncio.timeout`, and `anyio.CancelScope` behavior.
  - `StreamResponse` and `SendEventResponse` observe `http.disconnect` passively via `wait_close(receive)` and stop cooperatively between yielded chunks (for `SendEventResponse`, `ping_interval` ticks also check disconnect), or immediately when `send()` raises on an ASGI 2.4+ server. On an ASGI 2.3 server where `send()` does not raise on disconnect, an idle `StreamResponse` generator blocked mid-`await` without yielding is **not** actively cancelled.
  - `NextResponse` (both standalone and returned by `@middleware` / `NextResponse.from_app()`) does **not** watch `receive()` or actively cancel an idle generator or opaque downstream ASGI app on `http.disconnect` on ASGI 2.3 servers where `send()` does not raise. Downstream `StreamResponse` / `SendEventResponse` inside `@middleware` still receive `http.disconnect` through `share_receive(receive)`, and ASGI 2.4+ servers stop immediately when `send()` raises.
  - Note that `@middleware` / `NextResponse.from_app()` runs the wrapped *downstream* ASGI application in a child `asyncio.Task` so its `send()` calls can stream concurrently into `PipeStream`; the downstream app inherits `ContextVar` values, but `ContextVar` mutations inside the downstream app do not propagate back to the outer middleware's context.
- **Raw ASGI apps and closures capturing raw `receive`**: Outside `@request_response` / `@middleware` / `NextResponse.from_app()`, call `receive = share_receive(receive)` explicitly before constructing `Request` and passing `receive` to `StreamResponse` / `SendEventResponse` so both sides share the same coordinator instead of racing on raw `receive()`. User closures that directly capture the raw `receive` callable before `share_receive()` wraps it cannot be coordinated transparently.
- **Unconsumed non-empty request bodies and multiple leading empty frames**: To preserve request body messages and backpressure without draining unbounded uploads, `share_receive()` buffers at most one non-empty `http.request` chunk (or peeks past a single leading empty `body=b"", more_body=True` frame such as `httpx.ASGITransport` sends on `GET`). If an endpoint starts a long-lived stream on a request with an unconsumed non-empty body (for example, an unread `POST` upload) or multiple consecutive leading empty `more_body=True` frames, `http.disconnect` behind those unread frames cannot be observed until the body is read (or until `send()` fails on ASGI 2.4+). For long-lived streams on requests that may carry a body, either read/drain the body or run on an ASGI 2.4+ server.

### websocket_session

```{eval-rst}
.. autofunction:: baize.asgi.websocket_session
```

## Files

```{eval-rst}
.. autoclass:: baize.asgi.Files
```

## Pages

```{eval-rst}
.. autoclass:: baize.asgi.Pages
```
