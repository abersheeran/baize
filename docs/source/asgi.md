# ASGI (Asynchronous Server Gateway Interface)

BáiZé targets ASGI Core 3.0 and the ASGI HTTP/WebSocket sub-specification 2.5.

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

`Request` reads from `receive` directly, so the request body can be read while the response is streamed. Before reading the body, `Request.is_disconnected()` buffers at most one unread `http.request` frame. While that frame is buffered, further probes defer checking for disconnect until it is read.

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

On a closed connection, `send()` raises an `OSError` subclass. This triggers cleanup in `StreamingResponse` and `NextResponse`, and the exception propagates to the ASGI server. An idle stream without pings may wait for its next `send()` or for the server to cancel the task.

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

### middleware

```{eval-rst}
.. autofunction:: baize.asgi.middleware
```

`@request_response`, `@middleware`, and `NextResponse.from_app()` preserve repeated `Set-Cookie` headers and stream responses incrementally. Access all header values via `headers.getlist(...)` or `headers.multi_items()`.

`Headers` and `MutableHeaders` subclasses can override read hooks to expose a filtered view. For third-party containers, override `items()` or `multi_items()` to reflect the filtered view if `items()` bypasses `__iter__()` and `__getitem__()`. Subclasses overriding only `__getitem__()` use conservative scalar lookup.

`@middleware` and `NextResponse.from_app()` run the downstream app in a child task. Changes to `ContextVar` values in that task stay local to the task.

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
