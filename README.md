# BáiZé

[![Codecov](https://img.shields.io/codecov/c/github/abersheeran/baize?style=flat-square)](https://codecov.io/gh/abersheeran/baize)
[![PyPI - Python Version](https://img.shields.io/pypi/pyversions/baize?label=Support%20Python%20Version&style=flat-square)](https://pypi.org/project/baize/)

Powerful and exquisite WSGI/ASGI framework/toolkit. Only relies on the standard library.

Supports ASGI Core 3.0 with the ASGI HTTP/WebSocket sub-specification 2.5, and WSGI 1.0 (PEP 3333).

The minimize implementation of methods required in the Web framework. No redundant implementation means that you can freely customize functions without considering the conflict with baize's own implementation.

Under the ASGI/WSGI protocol, the interface of the request object and the response object is almost the same, only need to add or delete `await` in the appropriate place. In addition, it should be noted that ASGI supports WebSocket but WSGI does not.

- Type annotations as strict as possible (almost no Any)
- Support range file response, server-sent event response
- Support WebSocket (only ASGI)
- WSGI, ASGI routing to combine any application like [Django(wsgi)](https://docs.djangoproject.com/en/3.0/howto/deployment/wsgi/)/[Kuí(wsgi)](https://kui.aber.sh/wsgi/)/[Pyramid](https://trypyramid.com/)/[Bottle](https://bottlepy.org/)/[Flask](https://flask.palletsprojects.com/) or [Django(asgi)](https://docs.djangoproject.com/en/3.0/howto/deployment/asgi/)/[Kuí(asgi)](https://kui.aber.sh/asgi/)/[Starlette](https://www.starlette.io/)/[FastAPI](https://fastapi.tiangolo.com/)/[Sanic](https://sanic.readthedocs.io/en/stable/)/[Quart](https://pgjones.gitlab.io/quart/)

## Install

```
pip install -U baize
```

## Document and other website

[BáiZé Document](https://baize.aber.sh/)

If you have questions or idea, you can send it to [Discussions](https://github.com/abersheeran/baize/discussions).

## Quick Start

A short example for WSGI application, if you don't know what is WSGI, please read [PEP3333](https://www.python.org/dev/peps/pep-3333/).

```python
import time
from typing import Callable
from baize.wsgi import (
    decorator,
    request_response,
    Router,
    Request,
    Response,
    PlainTextResponse,
)


@decorator
def timer(request: Request, next_call: Callable[[Request], Response]) -> Response:
    start_time = time.time()
    response = next_call(request)
    end_time = time.time()
    response.headers["x-time"] = str(round((end_time - start_time) * 1000))
    return response


@request_response
@timer
def sayhi(request: Request) -> Response:
    return PlainTextResponse("hi, " + request.path_params["name"])


@request_response
@timer
def echo(request: Request) -> Response:
    return PlainTextResponse(request.body)


application = Router(
    ("/", PlainTextResponse("homepage")),
    ("/echo", echo),
    ("/sayhi/{name}", sayhi),
)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(application, interface="wsgi", port=8000)
```

A short example for ASGI application, if you don't know what is ASGI, please read [ASGI Documention](https://asgi.readthedocs.io/en/latest/).

```python
import time
from typing import Awaitable, Callable
from baize.asgi import (
    decorator,
    request_response,
    Router,
    Request,
    Response,
    PlainTextResponse,
)


@decorator
async def timer(
    request: Request, next_call: Callable[[Request], Awaitable[Response]]
) -> Response:
    start_time = time.time()
    response = await next_call(request)
    end_time = time.time()
    response.headers["x-time"] = str(round((end_time - start_time) * 1000))
    return response


@request_response
@timer
async def sayhi(request: Request) -> Response:
    return PlainTextResponse("hi, " + request.path_params["name"])


@request_response
@timer
async def echo(request: Request) -> Response:
    return PlainTextResponse(await request.body)


application = Router(
    ("/", PlainTextResponse("homepage")),
    ("/echo", echo),
    ("/sayhi/{name}", sayhi),
)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(application, interface="asgi3", port=8000)
```

## Middleware

Unlike `decorator` (which wraps view functions taking a `Request`), `middleware` wraps a WSGI or ASGI callable, such as a `Router` or a `@request_response` endpoint (placed above `@request_response`). Inside a middleware, `request` is a `NextRequest` (a mutable mapping over WSGI `environ` / ASGI `scope` whose body cannot be read directly so it remains available downstream), and `next_call(request)` invokes the wrapped callable and returns a `NextResponse`. You can also return any `Response` directly without calling `next_call` to short-circuit the request. ASGI middleware passes non-HTTP scopes such as `lifespan` and `websocket` directly through to the wrapped application. For HTTP requests, ASGI middleware strips `http.response.*` extensions it cannot forward from the downstream `scope["extensions"]`, so applications that negotiate extensions (such as `http.response.zerocopysend` or `http.response.pathsend`) fall back to standard HTTP response bodies.

A short example for WSGI middleware:

```python
import uuid
from collections.abc import Callable

from baize.wsgi import (
    NextRequest,
    NextResponse,
    PlainTextResponse,
    Request,
    Response,
    Router,
    middleware,
    request_response,
)


@middleware
def request_id(
    request: NextRequest, next_call: Callable[[NextRequest], NextResponse]
) -> Response:
    rid = request.headers.get("x-request-id") or uuid.uuid4().hex
    request["request_id"] = rid
    response = next_call(request)
    response.headers["x-request-id"] = rid
    return response


@request_response
def homepage(request: Request) -> Response:
    return PlainTextResponse(f"request_id: {request['request_id']}")


@request_response
def echo(request: Request) -> Response:
    return PlainTextResponse(request.body)


application = request_id(
    Router(
        ("/", homepage),
        ("/echo", echo),
    )
)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(application, interface="wsgi", port=8000)
```

A short example for ASGI middleware:

```python
import uuid
from collections.abc import Awaitable, Callable

from baize.asgi import (
    NextRequest,
    NextResponse,
    PlainTextResponse,
    Request,
    Response,
    Router,
    middleware,
    request_response,
)


@middleware
async def request_id(
    request: NextRequest,
    next_call: Callable[[NextRequest], Awaitable[NextResponse]],
) -> Response:
    rid = request.headers.get("x-request-id") or uuid.uuid4().hex
    request["request_id"] = rid
    response = await next_call(request)
    response.headers["x-request-id"] = rid
    return response


@request_response
async def homepage(request: Request) -> Response:
    return PlainTextResponse(f"request_id: {request['request_id']}")


@request_response
async def echo(request: Request) -> Response:
    return PlainTextResponse(await request.body)


application = request_id(
    Router(
        ("/", homepage),
        ("/echo", echo),
    )
)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(application, interface="asgi3", port=8000)
```

## License

Apache-2.0.
