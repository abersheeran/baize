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

`@request_response`, `@middleware`, and `NextResponse.from_app()` preserve repeated `Set-Cookie` headers (access all values via `headers.getlist(...)` or `headers.multi_items()`), stream responses incrementally, and wrap `receive` with `share_receive(receive)` so request body readers and disconnect listeners share a bounded coordinator without dropping body frames. Boundaries to keep in mind:

- **Custom header subclasses**: `Headers` / `MutableHeaders` subclasses overriding read hooks have their filtered view respected without re-expanding hidden values. On third-party containers whose `items()` does not delegate to `__iter__()` / `__getitem__()`, override `items()` or `multi_items()` consistently; subclasses overriding only `__getitem__()` use conservative scalar lookup.
- **Disconnect & ASGI 2.3**: `StreamResponse` and `SendEventResponse` observe `http.disconnect` via `wait_close(receive)` and stop cooperatively between yielded chunks (or immediately when `send()` raises on ASGI 2.4+). On ASGI 2.3 servers where `send()` does not raise on disconnect, an idle `StreamResponse` blocked mid-`await` and `NextResponse` itself are not actively cancelled. `@middleware` / `NextResponse.from_app()` runs the downstream app in a child task, so `ContextVar` mutations inside downstream do not propagate back.
- **`share_receive` boundaries**: Raw ASGI apps combining `Request` with streaming responses should call `receive = share_receive(receive)` explicitly; closures capturing the raw `receive` beforehand cannot be coordinated. To preserve backpressure, `share_receive` buffers at most one non-empty `http.request` chunk (or peeks past one leading empty `more_body=True` frame), so an unread upload body can defer disconnect observation until the body is read or `send()` fails.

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
