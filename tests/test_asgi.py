import asyncio
from contextvars import ContextVar
import json
import tempfile
from functools import partial
from inspect import cleandoc
from pathlib import Path
from typing import AsyncGenerator, Awaitable, Callable, Type

import anyio
import h11
import httpx
import pytest
import starlette.testclient
from starlette.responses import FileResponse as StarletteFileResponse
from starlette.testclient import TestClient

from baize.asgi import (
    ClientDisconnect,
    FileResponse,
    Files,
    Hosts,
    HTMLResponse,
    JSONResponse,
    Pages,
    PlainTextResponse,
    RedirectResponse,
    Request,
    Response,
    Router,
    SendEventResponse,
    StreamResponse,
    Subpaths,
    WebSocket,
    WebSocketDisconnect,
    decorator,
    request_response,
    websocket_session,
    middleware,
    NextRequest,
    NextResponse,
)
from baize.datastructures import FormData, Headers, MutableHeaders, UploadFile
from baize.exceptions import (
    HTTPException,
    MalformedJSON,
    MalformedMultipart,
    RequestEntityTooLarge,
    UnsupportedMediaType,
)
from baize.typing import Message, ServerSentEvent

starlette.testclient.WebSocketDisconnect = WebSocketDisconnect  # type: ignore


def test_request_scope_interface():
    """
    A Request can be instantiated with a scope, and presents a `Mapping`
    interface.
    """
    request = Request({"type": "http", "method": "GET", "path": "/abc/"})
    assert request["method"] == "GET"
    assert dict(request) == {"type": "http", "method": "GET", "path": "/abc/"}
    assert len(request) == 3
    # test eq
    assert request == Request({"type": "http", "method": "GET", "path": "/abc/"})
    assert request != Request(
        {"type": "http", "method": "GET", "path": "/abc/", "query_params": {}}
    )

    async def mock_receive() -> Message:
        return {}

    assert request != Request(
        {"type": "http", "method": "GET", "path": "/abc/"}, mock_receive
    )
    assert request != dict({"type": "http", "method": "GET", "path": "/abc/"})


@pytest.mark.asyncio
async def test_request_url():
    async def app(scope, receive, send):
        request = Request(scope, receive)
        data = {"method": request.method, "url": str(request.url)}
        response = JSONResponse(data)
        await response(scope, receive, send)

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        response = await client.get("/123?a=abc")
        assert response.json() == {
            "method": "GET",
            "url": "http://testserver/123?a=abc",
        }

        response = await client.get("https://example.org:123/")
        assert response.json() == {"method": "GET", "url": "https://example.org:123/"}


@pytest.mark.asyncio
async def test_request_query_params():
    async def app(scope, receive, send):
        request = Request(scope, receive)
        params = dict(request.query_params)
        response = JSONResponse({"params": params})
        await response(scope, receive, send)

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        response = await client.get("/?a=123&b=456")
        assert response.json() == {"params": {"a": "123", "b": "456"}}


@pytest.mark.asyncio
async def test_request_headers():
    async def app(scope, receive, send):
        request = Request(scope, receive)
        headers = dict(request.headers)
        headers.pop("user-agent")  # this is httpx version, delete it
        response = JSONResponse({"headers": headers})
        await response(scope, receive, send)

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        response = await client.get("/", headers={"host": "example.org"})
        assert response.json() == {
            "headers": {
                "host": "example.org",
                "accept-encoding": "gzip, deflate",
                "accept": "*/*",
                "connection": "keep-alive",
            }
        }


@pytest.mark.asyncio
async def test_request_client():
    async def app(scope, receive, send):
        request = Request(scope, receive)
        response = JSONResponse(
            {"host": request.client.host, "port": request.client.port}
        )
        await response(scope, receive, send)

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        response = await client.get("/")
        assert response.json() == {"host": "127.0.0.1", "port": 123}


@pytest.mark.asyncio
async def test_request_body():
    async def app(scope, receive, send):
        request = Request(scope, receive)
        body = await request.body
        response = JSONResponse({"body": body.decode()})
        await response(scope, receive, send)

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        response = await client.get("/")
        assert response.json() == {"body": ""}

        response = await client.post("/", json={"a": "123"})
        inner_json = json.loads(response.json()["body"])
        assert inner_json == {"a": "123"}

        response = await client.post("/", content="abc")
        assert response.json() == {"body": "abc"}


@pytest.mark.asyncio
async def test_request_stream():
    async def app(scope, receive, send):
        request = Request(scope, receive)
        body = b""
        async for chunk in request.stream():
            body += chunk
        response = JSONResponse({"body": body.decode()})
        await response(scope, receive, send)

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        response = await client.get("/")
        assert response.json() == {"body": ""}

        response = await client.post("/", json={"a": "123"})
        inner_json = json.loads(response.json()["body"])
        assert inner_json == {"a": "123"}

        response = await client.post("/", content="abc")
        assert response.json() == {"body": "abc"}


@pytest.mark.asyncio
async def test_request_form_urlencoded():
    async def app(scope, receive, send):
        request = Request(scope, receive)
        form = await request.form
        response = JSONResponse({"form": dict(form)})
        await response(scope, receive, send)
        await request.close()

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        response = await client.post("/", data={"abc": "123 @"})
        assert response.json() == {"form": {"abc": "123 @"}}

        with pytest.raises(UnsupportedMediaType):
            response = await client.post(
                "/", data={"abc": "123 @"}, headers={"content-type": "application/json"}
            )


@pytest.mark.asyncio
async def test_request_multipart_form():
    async def app(scope, receive, send):
        request = Request(scope, receive)
        form = await request.form
        file = form["file-key"]
        assert isinstance(file, UploadFile)
        assert await file.aread() == b"temporary file"
        response = JSONResponse({"file": file.filename})
        await response(scope, receive, send)
        await request.close()

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        with tempfile.SpooledTemporaryFile(1024) as file:
            file.write(b"temporary file")
            file.seek(0, 0)
            response = await client.post(
                "/", data={"abc": "123 @"}, files={"file-key": file}
            )
            assert response.json() == {"file": "None"}

        with pytest.raises(MalformedMultipart):
            response = await client.post(
                "/", content=b"xxxx", headers={"content-type": "multipart/form-data"}
            )


@pytest.mark.asyncio
async def test_request_multipart_form_limit():
    class FRequest(Request):
        async def _parse_multipart(self, boundary: bytes, charset: str) -> FormData:
            from baize.multipart_helper import parse_async_stream as parse_multipart

            return FormData(
                await parse_multipart(
                    self.stream(),
                    boundary,
                    charset,
                    file_factory=UploadFile,
                    max_form_parts=2,
                    max_form_memory_size=1024,
                )
            )

    async def app(scope, receive, send):
        await FRequest(scope, receive).form

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        with pytest.raises(RequestEntityTooLarge):
            with tempfile.SpooledTemporaryFile(1024) as file:
                file.write(b"temporary file")
                file.seek(0, 0)
                await client.post(
                    "/", data={"part1": "1", "part2": "2"}, files={"file-key": file}
                )

        with pytest.raises(RequestEntityTooLarge):
            with tempfile.SpooledTemporaryFile(1024) as file:
                file.write(b"temporary file")
                file.seek(0, 0)
                await client.post(
                    "/", data={"abc": "*" * 2048}, files={"file-key": file}
                )


@pytest.mark.asyncio
async def test_request_body_then_stream():
    async def app(scope, receive, send):
        request = Request(scope, receive)
        body = await request.body
        chunks = b""
        async for chunk in request.stream():
            chunks += chunk
        response = JSONResponse({"body": body.decode(), "stream": chunks.decode()})
        await response(scope, receive, send)

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        response = await client.post("/", content="abc")
        assert response.json() == {"body": "abc", "stream": "abc"}


@pytest.mark.asyncio
async def test_request_stream_then_body():
    async def app(scope, receive, send):
        request = Request(scope, receive)
        chunks = b""
        async for chunk in request.stream():
            chunks += chunk
        try:
            body = await request.body
        except RuntimeError:
            body = b"<stream consumed>"
        response = JSONResponse({"body": body.decode(), "stream": chunks.decode()})
        await response(scope, receive, send)

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        response = await client.post("/", content="abc")
        assert response.json() == {"body": "<stream consumed>", "stream": "abc"}


@pytest.mark.asyncio
async def test_request_json():
    async def app(scope, receive, send):
        request = Request(scope, receive)
        data = await request.json
        response = JSONResponse({"json": data})
        await response(scope, receive, send)

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        response = await client.post("/", json={"a": "123"})
        assert response.json() == {"json": {"a": "123"}}

        with pytest.raises(UnsupportedMediaType):
            response = await client.post(
                "/",
                data={"abc": "123 @"},
                headers={"content-type": "application/x-www-form-urlencoded"},
            )

        with pytest.raises(MalformedJSON):
            response = await client.post(
                "/", content=b"abc", headers={"content-type": "application/json"}
            )


@pytest.mark.asyncio
async def test_request_without_setting_receive():
    """
    If Request is instantiated without the receive channel, then .body()
    is not available.
    """

    async def app(scope, receive, send):
        request = Request(scope)
        try:
            data = await request.json
        except NotImplementedError:
            data = "Receive channel not available"
        response = JSONResponse({"json": data})
        await response(scope, receive, send)

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        response = await client.post("/", json={"a": "123"})
        assert response.json() == {"json": "Receive channel not available"}


@pytest.mark.asyncio
async def test_request_disconnect():
    """
    If a client disconnect occurs while reading request body
    then ClientDisconnect should be raised.
    """

    async def app(scope, receive, send):
        request = Request(scope, receive)
        await request.body

    async def receiver():
        return {"type": "http.disconnect"}

    scope = {"type": "http", "method": "POST", "path": "/"}
    with pytest.raises(ClientDisconnect):
        await app(scope, receiver, None)


@pytest.mark.asyncio
async def test_request_is_disconnected():
    """
    If a client disconnect occurs while reading request body
    then ClientDisconnect should be raised.
    """
    disconnected_after_response = None

    async def app(scope, receive, send):
        nonlocal disconnected_after_response

        request = Request(scope, receive)
        await request.body
        disconnected = await request.is_disconnected()
        response = JSONResponse({"disconnected": disconnected})
        await response(scope, receive, send)
        disconnected_after_response = await request.is_disconnected()

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        response = await client.get("/")
        assert response.json() == {"disconnected": False}
        assert disconnected_after_response


@pytest.mark.asyncio
async def test_request_is_disconnected_before_reading_body():
    messages = iter([{"type": "http.disconnect"}])

    async def receive():
        return next(messages)

    request = Request({"type": "http"}, receive)
    assert await request.is_disconnected()
    with pytest.raises(ClientDisconnect):
        await request.body


@pytest.mark.asyncio
async def test_request_disconnect_probe_buffers_one_frame():
    messages = iter(
        [
            {"type": "http.request", "body": b"first", "more_body": False},
            {"type": "http.disconnect"},
        ]
    )

    async def receive():
        return next(messages)

    request = Request({"type": "http"}, receive)
    assert not await request.is_disconnected()
    assert not await request.is_disconnected()
    assert await request.body == b"first"
    assert await request.is_disconnected()


@pytest.mark.asyncio
async def test_request_cookies():
    async def app(scope, receive, send):
        request = Request(scope, receive)
        mycookie = request.cookies.get("mycookie")
        if mycookie:
            response = PlainTextResponse(mycookie)
        else:
            response = PlainTextResponse("Hello, world!")
            response.set_cookie("mycookie", "Hello, cookies!")

        await response(scope, receive, send)

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        response = await client.get("/")
        assert response.text == "Hello, world!"
        response = await client.get("/")
        assert response.text == "Hello, cookies!"


@pytest.mark.asyncio
async def test_cookie_lenient_parsing():
    """
    The following test is based on a cookie set by Okta, a well-known authorization
    service. It turns out that it's common practice to set cookies that would be
    invalid according to the spec.
    """
    tough_cookie = (
        "provider-oauth-nonce=validAsciiblabla; "
        'okta-oauth-redirect-params={"responseType":"code","state":"somestate",'
        '"nonce":"somenonce","scopes":["openid","profile","email","phone"],'
        '"urls":{"issuer":"https://subdomain.okta.com/oauth2/authServer",'
        '"authorizeUrl":"https://subdomain.okta.com/oauth2/authServer/v1/authorize",'
        '"userinfoUrl":"https://subdomain.okta.com/oauth2/authServer/v1/userinfo"}}; '
        "importantCookie=importantValue; sessionCookie=importantSessionValue"
    )
    expected_keys = {
        "importantCookie",
        "okta-oauth-redirect-params",
        "provider-oauth-nonce",
        "sessionCookie",
    }

    async def app(scope, receive, send):
        request = Request(scope, receive)
        response = JSONResponse({"cookies": request.cookies})
        await response(scope, receive, send)

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        response = await client.get("/", headers={"cookie": tough_cookie})
        result = response.json()
        assert len(result["cookies"]) == 4
        assert set(result["cookies"].keys()) == expected_keys


# These test cases copied from Tornado's implementation
@pytest.mark.parametrize(
    "set_cookie,expected",
    [
        ("chips=ahoy; vienna=finger", {"chips": "ahoy", "vienna": "finger"}),
        # all semicolons are delimiters, even within quotes
        (
            'keebler="E=mc2; L=\\"Loves\\"; fudge=\\012;"',
            {"keebler": '"E=mc2', "L": '\\"Loves\\"', "fudge": "\\012", "": '"'},
        ),
        # Illegal cookies that have an '=' char in an unquoted value.
        ("keebler=E=mc2", {"keebler": "E=mc2"}),
        # Cookies with ':' character in their name.
        ("key:term=value:term", {"key:term": "value:term"}),
        # Cookies with '[' and ']'.
        ("a=b; c=[; d=r; f=h", {"a": "b", "c": "[", "d": "r", "f": "h"}),
        # Cookies that RFC6265 allows.
        ("a=b; Domain=example.com", {"a": "b", "Domain": "example.com"}),
        # parse_cookie() keeps only the last cookie with the same name.
        ("a=b; h=i; a=c", {"a": "c", "h": "i"}),
    ],
)
@pytest.mark.asyncio
async def test_cookies_edge_cases(set_cookie, expected):
    async def app(scope, receive, send):
        request = Request(scope, receive)
        response = JSONResponse({"cookies": request.cookies})
        await response(scope, receive, send)

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        response = await client.get("/", headers={"cookie": set_cookie})
        result = response.json()
        assert result["cookies"] == expected


@pytest.mark.parametrize(
    "set_cookie,expected",
    [
        # Chunks without an equals sign appear as unnamed values per
        # https://bugzilla.mozilla.org/show_bug.cgi?id=169091
        (
            "abc=def; unnamed; django_language=en",
            {"": "unnamed", "abc": "def", "django_language": "en"},
        ),
        # Even a double quote may be an unamed value.
        ('a=b; "; c=d', {"a": "b", "": '"', "c": "d"}),
        # Spaces in names and values, and an equals sign in values.
        ("a b c=d e = f; gh=i", {"a b c": "d e = f", "gh": "i"}),
        # More characters the spec forbids.
        ('a   b,c<>@:/[]?{}=d  "  =e,f g', {"a   b,c<>@:/[]?{}": 'd  "  =e,f g'}),
        # Unicode characters. The spec only allows ASCII.
        # ("saint=André Bessette", {"saint": "André Bessette"}),
        # Browsers don't send extra whitespace or semicolons in Cookie headers,
        # but cookie_parser() should parse whitespace the same way
        # document.cookie parses whitespace.
        # ("  =  b  ;  ;  =  ;   c  =  ;  ", {"": "b", "c": ""}),
    ],
)
@pytest.mark.asyncio
async def test_cookies_invalid(set_cookie, expected):
    """
    Cookie strings that are against the RFC6265 spec but which browsers will send if set
    via document.cookie.
    """

    async def app(scope, receive, send):
        request = Request(scope, receive)
        response = JSONResponse({"cookies": request.cookies})
        await response(scope, receive, send)

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        response = await client.get("/", headers={"cookie": set_cookie})
        result = response.json()
        assert result["cookies"] == expected


# ######################################################################################
# ################################# Responses tests ####################################
# ######################################################################################


@pytest.mark.asyncio
async def test_response_headers():
    async def app(scope, receive, send):
        headers = {"x-header-1": "123", "x-header-2": "456"}
        response = PlainTextResponse("hello, world", headers=headers)
        response.headers["x-header-2"] = "789"
        await response(scope, receive, send)

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        response = await client.get("/")
        assert response.headers["x-header-1"] == "123"
        assert response.headers["x-header-2"] == "789"


@pytest.mark.asyncio
async def test_set_cookie():
    response = PlainTextResponse("Hello, world!", media_type="text/plain")
    response.set_cookie(
        "mycookie",
        "myvalue",
        max_age=10,
        expires=10,
        path="/",
        domain="localhost",
        secure=True,
        httponly=True,
        samesite="none",
    )

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(response)
    ) as client:
        response = await client.get("/")
        assert response.text == "Hello, world!"


@pytest.mark.asyncio
async def test_delete_cookie():
    async def app(scope, receive, send):
        request = Request(scope, receive)
        response = PlainTextResponse("Hello, world!", media_type="text/plain")
        if request.cookies.get("mycookie"):
            response.delete_cookie("mycookie")
        else:
            response.set_cookie("mycookie", "myvalue")
        await response(scope, receive, send)

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        response = await client.get("/")
        assert response.cookies["mycookie"]
        response = await client.get("/")
        assert not response.cookies.get("mycookie")


@pytest.mark.asyncio
async def test_redirect_response():
    async def app(scope, receive, send):
        if scope["path"] == "/":
            response = PlainTextResponse("hello, world")
        else:
            response = RedirectResponse("/")
        await response(scope, receive, send)

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        response = await client.get("/redirect", follow_redirects=True)
        assert response.text == "hello, world"
        assert response.url == "http://testserver/"


@pytest.mark.asyncio
async def test_stream_response():
    async def generator(num: int) -> AsyncGenerator[bytes, None]:
        for i in range(num):
            yield str(i).encode("utf-8")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(StreamResponse(generator(10))),
        base_url="http://testServer/",
    ) as client:
        response = await client.get("/")
        assert response.content == b"".join(str(i).encode("utf-8") for i in range(10))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response_class, chunk, close_error",
    [
        pytest.param(StreamResponse, b"hello", None, id="stream"),
        pytest.param(SendEventResponse, ServerSentEvent(data="hello"), None, id="sse"),
        pytest.param(
            SendEventResponse,
            ServerSentEvent(data="hello"),
            ValueError("close error"),
            id="sse-close-error",
        ),
    ],
)
async def test_streaming_response_send_disconnect(response_class, chunk, close_error):
    cleaned = asyncio.Event()
    disconnect = ConnectionResetError("client disconnected")

    async def generator():
        try:
            while True:
                yield chunk
        finally:
            await asyncio.sleep(0)
            cleaned.set()
            if close_error is not None:
                raise close_error

    async def receive():
        pytest.fail("Streaming responses should not read from receive()")

    async def send(message):
        if message["type"] == "http.response.body":
            assert message["more_body"]
            raise disconnect

    response = response_class(generator())
    scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.5"}}
    with pytest.raises(ConnectionResetError) as exc_info:
        await asyncio.wait_for(response(scope, receive, send), timeout=2)
    assert exc_info.value is disconnect
    assert cleaned.is_set()


@pytest.mark.asyncio
async def test_stream_response_propagates_application_oserror():
    error = FileNotFoundError("missing stream source")

    async def generator():
        yield b"first"
        raise error

    with pytest.raises(FileNotFoundError) as exc_info:
        await _run_asgi(StreamResponse(generator()))
    assert exc_info.value is error


README = """\
# BáiZé

Powerful and exquisite WSGI/ASGI framework/toolkit.

The minimize implementation of methods required in the Web framework. No redundant implementation means that you can freely customize functions without considering the conflict with baize's own implementation.

Under the ASGI/WSGI protocol, the interface of the request object and the response object is almost the same, only need to add or delete `await` in the appropriate place. In addition, it should be noted that ASGI supports WebSocket but WSGI does not.
"""


@pytest.mark.parametrize(
    "response_class",
    [
        FileResponse,
        partial(FileResponse, chunk_size=1),
        partial(FileResponse, chunk_size=len(README.encode("utf8"))),
    ],
)
@pytest.mark.asyncio
async def test_file_response(tmp_path: Path, response_class: Type[FileResponse]):
    filepath = tmp_path / "README.txt"
    filepath.write_bytes(README.encode("utf8"))

    async def app(scope, r, s):
        return await response_class(str(filepath))(scope, r, s)

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        response = await client.get("/")
        assert response.status_code == 200
        assert response.headers["content-length"] == str(len(README.encode("utf8")))
        assert response.text == README

        response = await client.head("/")
        assert response.status_code == 200
        assert response.headers["content-length"] == str(len(README.encode("utf8")))
        assert response.content == b""

        response = await client.get("/", headers={"Range": "bytes=0-100"})
        assert response.status_code == 206
        assert response.headers["content-length"] == str(101)
        assert response.content == README.encode("utf8")[:101]

        response = await client.head("/", headers={"Range": "bytes=0-100"})
        assert response.status_code == 206
        assert response.headers["content-length"] == str(101)
        assert response.content == b""

        response = await client.get("/", headers={"Range": "bytes=0-100, 200-300"})
        assert response.status_code == 206
        assert response.headers["content-length"] == str(370)

        response = await client.head("/", headers={"Range": "bytes=0-100, 200-300"})
        assert response.status_code == 206
        assert response.headers["content-length"] == str(370)
        assert response.content == b""

        response = await client.head(
            "/",
            headers={
                "Range": "bytes=200-300",
                "if-range": response.headers["etag"][:-1],
            },
        )
        assert response.status_code == 200
        response = await client.head(
            "/",
            headers={
                "Range": "bytes=200-300",
                "if-range": response.headers["etag"],
            },
        )
        assert response.status_code == 206

        response = await client.head("/", headers={"Range": "bytes: 0-1000"})
        assert response.status_code == 400

        response = await client.head(
            "/", headers={"Range": f"bytes=0-{len(README.encode('utf8')) + 1}"}
        )
        assert response.status_code == 206

        response = await client.head(
            "/", headers={"Range": f"bytes={len(README.encode('utf8')) + 1}-"}
        )
        assert response.status_code == 416
        assert response.headers["Content-Range"] == f"*/{len(README.encode('utf8'))}"


@pytest.mark.asyncio
async def test_file_response_with_directory(tmp_path: Path):
    with pytest.raises(IsADirectoryError):
        FileResponse(str(tmp_path))


@pytest.mark.asyncio
async def test_file_response_with_download_name(tmp_path: Path):
    filepath = tmp_path / "README"
    filepath.write_bytes(README.encode("utf8"))
    file_response = FileResponse(str(filepath), download_name="README.txt")
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(file_response), base_url="http://testServer/"
    ) as client:
        response = await client.get("/")
        assert (
            response.headers["content-disposition"]
            == "attachment; filename=\"README.txt\"; filename*=utf-8''README.txt"
        )


@pytest.mark.asyncio
async def test_send_event_response():
    async def send_events() -> AsyncGenerator[ServerSentEvent, None]:
        yield ServerSentEvent(data="hello\nworld")
        await asyncio.sleep(0.2)
        yield ServerSentEvent(data="nothing", event="nothing")
        yield ServerSentEvent(event="only-event")

    expected_events = (
        cleandoc(
            """
            data: hello
            data: world

            event: nothing
            data: nothing

            event: only-event
            """
        )
        + "\n\n"
    )

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            SendEventResponse(send_events(), ping_interval=0.1)
        ),
        base_url="http://testServer/",
    ) as client:
        async with client.stream("GET", "/") as resp:
            resp.raise_for_status()
            events = ""
            async for line in resp.aiter_lines():
                events += line + "\n"
            assert events.replace(": ping\n\n", "") == expected_events

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            SendEventResponse(
                send_events(),
                headers={"custom-header": "value"},
                ping_interval=0.1,
            )
        ),
        base_url="http://testServer/",
    ) as client:
        async with client.stream("GET", "/") as resp:
            resp.raise_for_status()
            assert resp.headers["custom-header"] == "value"
            events = ""
            async for line in resp.aiter_lines():
                events += line + "\n"
            assert events.replace(": ping\n\n", "") == expected_events


@pytest.mark.asyncio
async def test_send_event_response_raise_exception():
    async def send_events() -> AsyncGenerator[ServerSentEvent, None]:
        yield ServerSentEvent(data="hello\nworld")
        await asyncio.sleep(0.2)
        raise Exception("Something went wrong")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            SendEventResponse(send_events(), ping_interval=0.1)
        ),
        base_url="http://testServer/",
    ) as client:
        with pytest.raises(Exception, match="Something went wrong"):
            async with client.stream("GET", "/") as resp:
                resp.raise_for_status()
                events = ""
                async for line in resp.aiter_lines():
                    events += line


@pytest.mark.asyncio
async def test_send_event_response_be_killed():
    killed = False

    async def send_events() -> AsyncGenerator[ServerSentEvent, None]:
        nonlocal killed

        try:
            for _ in range(10):
                yield ServerSentEvent(data="hello\nworld")
        finally:
            killed = True

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            SendEventResponse(send_events(), ping_interval=0.1)
        ),
        base_url="http://testServer/",
    ) as client:
        async with client.stream("GET", "/") as resp:
            resp.raise_for_status()
            await resp.aread()

    assert killed


@pytest.mark.parametrize(
    "response_class",
    [
        PlainTextResponse,
        HTMLResponse,
        JSONResponse,
        RedirectResponse,
        StreamResponse,
        FileResponse,
        SendEventResponse,
    ],
)
def test_responses_inherit(response_class):
    assert issubclass(response_class, Response)


# ######################################################################################
# ################################# WebSocket tests ####################################
# ######################################################################################

# Hook websocket TestClient
starlette.testclient._is_asgi3 = lambda *args, **kwargs: True


def test_websocket_send_and_receive_text():
    @websocket_session
    async def app(websocket: WebSocket) -> None:
        await websocket.accept()
        data = await websocket.receive_text()
        await websocket.send_text("Message was: " + data)
        await websocket.close()

    client = TestClient(app)
    with client.websocket_connect("/") as websocket:
        websocket.send_text("Hello, world!")
        data = websocket.receive_text()
        assert data == "Message was: Hello, world!"


def test_websocket_send_and_receive_bytes():
    @websocket_session
    async def app(websocket: WebSocket) -> None:
        await websocket.accept()
        data = await websocket.receive_bytes()
        await websocket.send_bytes(b"Message was: " + data)
        await websocket.close()

    client = TestClient(app)
    with client.websocket_connect("/") as websocket:
        websocket.send_bytes(b"Hello, world!")
        data = websocket.receive_bytes()
        assert data == b"Message was: Hello, world!"


def test_websocket_iter_text():
    @websocket_session
    async def app(websocket: WebSocket) -> None:
        await websocket.accept()
        async for data in websocket.iter_text():
            await websocket.send_text("Message was: " + data)

    client = TestClient(app)
    with client.websocket_connect("/") as websocket:
        websocket.send_text("Hello, world!")
        data = websocket.receive_text()
        assert data == "Message was: Hello, world!"


def test_websocket_iter_bytes():
    @websocket_session
    async def app(websocket: WebSocket) -> None:
        await websocket.accept()
        async for data in websocket.iter_bytes():
            await websocket.send_bytes(b"Message was: " + data)

    client = TestClient(app)
    with client.websocket_connect("/") as websocket:
        websocket.send_bytes(b"Hello, world!")
        data = websocket.receive_bytes()
        assert data == b"Message was: Hello, world!"


def test_websocket_concurrency_pattern():
    @websocket_session
    async def app(websocket: WebSocket) -> None:
        async def reader(websocket: WebSocket, queue: "asyncio.Queue[str]") -> None:
            async for data in websocket.iter_text():
                await queue.put(data)

        async def writer(websocket: WebSocket, queue: "asyncio.Queue[str]") -> None:
            while True:
                message = await queue.get()
                await websocket.send_text(message)

        queue: "asyncio.Queue[str]" = asyncio.Queue()
        await websocket.accept()
        done, pending = await asyncio.wait(
            (
                asyncio.ensure_future(reader(websocket=websocket, queue=queue)),
                asyncio.ensure_future(writer(websocket=websocket, queue=queue)),
            ),
            return_when=asyncio.FIRST_COMPLETED,
        )
        [task.cancel() for task in pending]
        [task.result() for task in done]
        await websocket.close()

    client = TestClient(app)
    with client.websocket_connect("/") as websocket:
        websocket.send_text("hello world")
        data = websocket.receive_text()
        assert data == "hello world"


def test_client_close():
    @websocket_session
    async def app(websocket: WebSocket) -> None:
        await websocket.accept()
        try:
            await websocket.receive_text()
        except WebSocketDisconnect as exc:
            assert exc.code == 1001
            assert repr(exc) == "WebSocketDisconnect(code=1001, reason=)"

    client = TestClient(app)
    with client.websocket_connect("/") as websocket:
        websocket.close(code=1001)


def test_application_close():
    async def app_close(scope, receive, send):
        websocket = WebSocket(scope, receive=receive, send=send)
        await websocket.accept()
        await websocket.close(1001)

    client = TestClient(app_close)
    with client.websocket_connect("/") as websocket:
        with pytest.raises(WebSocketDisconnect) as exc:
            websocket.receive_text()
        assert exc.value.code == 1001

    async def app_after_close(scope, receive, send):
        websocket = WebSocket(scope, receive=receive, send=send)
        await websocket.accept()
        await websocket.close()
        with pytest.raises(RuntimeError):
            await websocket.send_text("after close")

    client = TestClient(app_after_close)
    with client.websocket_connect("/") as websocket:
        with pytest.raises(WebSocketDisconnect) as exc:
            websocket.receive_text()
        assert exc.value.code == 1000


def test_rejected_connection():
    @websocket_session
    async def app(websocket: WebSocket) -> None:
        await websocket.close(1001)

    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/"):
            pass
    assert exc.value.code == 1001


def test_subprotocol():
    @websocket_session
    async def app(websocket: WebSocket) -> None:
        assert websocket["subprotocols"] == ["soap", "wamp"]
        await websocket.accept(subprotocol="wamp")
        await websocket.close()

    client = TestClient(app)
    with client.websocket_connect("/", subprotocols=["soap", "wamp"]) as websocket:
        assert websocket.accepted_subprotocol == "wamp"


def test_duplicate_disconnect():
    @websocket_session
    async def app(websocket: WebSocket) -> None:
        await websocket.accept()
        message = await websocket.receive()
        assert message["type"] == "websocket.disconnect"
        message = await websocket.receive()

    client = TestClient(app)
    with pytest.raises(RuntimeError):
        with client.websocket_connect("/") as websocket:
            websocket.close()


def test_websocket_scope_interface():
    """
    A WebSocket can be instantiated with a scope, and presents a `Mapping`
    interface.
    """

    async def mock_receive() -> Message:
        return {}

    async def mock_send(message: Message) -> None: ...

    websocket = WebSocket(
        {"type": "websocket", "path": "/abc/", "headers": []},
        receive=mock_receive,
        send=mock_send,
    )
    assert websocket["type"] == "websocket"
    assert dict(websocket) == {"type": "websocket", "path": "/abc/", "headers": []}
    assert len(websocket) == 3


# ######################################################################################
# #################################### Route tests #####################################
# ######################################################################################


@pytest.mark.asyncio
async def test_router():
    @request_response
    async def path(request: Request) -> Response:
        return JSONResponse(request.path_params)

    @request_response
    async def redirect(request: Request) -> Response:
        return RedirectResponse("/cat")

    router = Router(
        ("/", PlainTextResponse("homepage")),
        ("/redirect", redirect),
        ("/{path}", path),
    )
    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(router)
    ) as client:
        assert (await client.get("/")).text == "homepage"
        assert (await client.get("/baize")).json() == {"path": "baize"}
        assert (await client.get("/baize/")).status_code == 404
        assert (await client.get("/redirect")).headers["location"] == "/cat"


@pytest.mark.asyncio
async def test_subpaths():
    @request_response
    async def root(request: Request) -> Response:
        return PlainTextResponse(request.get("root_path", ""))

    @request_response
    async def path(request: Request) -> Response:
        return PlainTextResponse(request["path"])

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            Subpaths(
                ("/frist", root),
                ("/latest", path),
            )
        ),
        base_url="http://testServer/",
    ) as client:
        assert (await client.get("/")).status_code == 404
        assert (await client.get("/frist")).text == "/frist"
        assert (await client.get("/latest")).text == ""

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            Subpaths(
                ("", path),
                ("/root", root),
            )
        ),
        base_url="http://testServer/",
    ) as client:
        assert (await client.get("/")).text == "/"
        assert (await client.get("/root/")).text == "/root/"


@pytest.mark.asyncio
async def test_hosts():
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(
            Hosts(
                ("testServer", PlainTextResponse("testServer")),
                (".*", PlainTextResponse("default host")),
            )
        ),
        base_url="http://testServer/",
    ) as client:
        assert (
            await client.get("/", headers={"host": "testServer"})
        ).text == "testServer"
        assert (
            await client.get("/", headers={"host": "hhhhhhh"})
        ).text == "default host"
        assert (
            await client.get("/", headers={"host": "qwe\ndsf"})
        ).text == "Invalid host"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "app",
    [
        Files(Path(__file__).absolute().parent.parent / "baize"),
        Files(".", "baize"),
        Files(".", "baize", handle_404=PlainTextResponse("", 404)),
    ],
)
async def test_files(app):
    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        resp = await client.get("/py.typed")
        assert resp.text == ""

        assert (
            await client.get(
                "/py.typed", headers={"if-none-match": resp.headers["etag"]}
            )
        ).status_code == 304

        assert (
            await client.get(
                "/py.typed", headers={"if-none-match": "W/" + resp.headers["etag"]}
            )
        ).status_code == 304

        assert (
            await client.get("/py.typed", headers={"if-none-match": "*"})
        ).status_code == 304

        assert (
            await client.get(
                "/py.typed",
                headers={"if-modified-since": resp.headers["last-modified"]},
            )
        ).status_code == 304

        assert (
            await client.get(
                "/py.typed",
                headers={
                    "if-modified-since": resp.headers["last-modified"],
                    "if-none-match": resp.headers["etag"],
                },
            )
        ).status_code == 304

        if app.handle_404 is None:
            with pytest.raises(HTTPException):
                await client.get("/")

            with pytest.raises(HTTPException):
                await client.get("/%2E%2E/baize/%2E%2E/%2E%2E/README.md")

        else:
            assert (await client.get("/")).status_code == 404


@pytest.mark.asyncio
async def test_pages(tmpdir):
    (tmpdir / "index.html").write_text(
        "<html><body>index</body></html>", encoding="utf8"
    )
    (tmpdir / "dir").mkdir()
    (tmpdir / "dir" / "index.html").write_text(
        "<html><body>dir index</body></html>", encoding="utf8"
    )

    app = Pages(tmpdir)
    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        resp = await client.get("/")
        assert resp.status_code == 200
        assert resp.text == "<html><body>index</body></html>"

        resp = await client.get("/index")
        assert resp.status_code == 200
        assert resp.text == "<html><body>index</body></html>"

        assert (
            await client.get(
                "/", headers={"if-modified-since": resp.headers["last-modified"]}
            )
        ).status_code == 304

        assert (
            await client.get("/", headers={"if-none-match": resp.headers["etag"]})
        ).status_code == 304

        assert (
            await client.get(
                "/",
                headers={
                    "if-modified-since": resp.headers["last-modified"],
                    "if-none-match": resp.headers["etag"],
                },
            )
        ).status_code == 304

        resp = await client.get("/dir")
        assert resp.status_code == 307
        assert resp.headers["location"] == "//testserver/dir/"

        with pytest.raises(HTTPException):
            await client.get("/d")

    app = Pages(tmpdir, handle_404=PlainTextResponse("", 404))
    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        assert (await client.get("/d")).status_code == 404


# ######################################################################################
# #################################### Shortcut tests ##################################
# ######################################################################################


@pytest.mark.asyncio
async def test_request_response():
    @request_response
    async def view(request: Request) -> Response:
        return PlainTextResponse(await request.body)

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(view)
    ) as client:
        assert (await client.get("/")).text == ""
        assert (await client.post("/", content="hello")).text == "hello"

    client = TestClient(view)
    with pytest.raises(
        (WebSocketDisconnect, starlette.testclient.WebSocketDenialResponse)
    ):
        with client.websocket_connect("/"):
            pass


@pytest.mark.asyncio
async def test_websocket_session():
    @websocket_session
    async def view(websocket: WebSocket) -> None:
        await websocket.accept()
        await websocket.close()

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(view)
    ) as client:
        assert (await client.get("/")).status_code == 404


@pytest.mark.asyncio
async def test_decorator():
    @decorator
    async def decorator_func(
        request: Request, handler: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await handler(request)
        response.headers["X-Middleware"] = "1"
        return response

    @request_response
    @decorator_func
    async def view(request: Request) -> Response:
        return PlainTextResponse(await request.body)

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(view)
    ) as client:
        assert (await client.get("/")).headers["X-Middleware"] == "1"


@pytest.mark.asyncio
async def test_middleware():
    @middleware
    async def m(
        request: NextRequest, handler: Callable[[NextRequest], Awaitable[NextResponse]]
    ) -> Response:
        response = await handler(request)
        response.headers["X-Middleware"] = "1"
        return response

    @m
    @request_response
    async def view(request: Request) -> Response:
        return PlainTextResponse(await request.body)

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(view)
    ) as client:
        response = await client.post("/", content="x")
        assert response.headers["X-Middleware"] == "1"
        assert response.text == "x"


@pytest.mark.asyncio
async def test_next_request():
    async def app(scope, receive, send):
        request = NextRequest(scope, receive)
        request["KEY"] = "VALUE"
        del request["KEY"]
        response = await NextResponse.from_app(PlainTextResponse(""), request)
        await response(scope, receive, send)

    async with httpx.AsyncClient(
        base_url="http://testServer/", transport=httpx.ASGITransport(app)
    ) as client:
        assert (await client.get("/")).status_code == 200

    async def read_body(scope, receive, send):
        request = NextRequest(scope, receive)
        await request.body
        response = await NextResponse.from_app(PlainTextResponse(""), request)
        await response(scope, receive, send)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(read_body), base_url="http://testServer/"
    ) as client:
        with pytest.raises(RuntimeError):
            await client.post("/", content="hello")


async def _run_asgi(app, *, scope=None, messages=None):
    req_scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.5"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "headers": [],
    }
    if scope:
        req_scope.update(scope)
    queue = list(
        messages or [{"type": "http.request", "body": b"", "more_body": False}]
    )
    sent = []
    done = asyncio.Event()

    async def receive():
        if queue:
            return queue.pop(0)
        await done.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        sent.append(message)

    try:
        await app(req_scope, receive, send)
    finally:
        done.set()
    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(
        m.get("body", b"") for m in sent if m["type"] == "http.response.body"
    )
    return start["status"], start.get("headers", []), body


@pytest.mark.asyncio
async def test_asgi_middleware_core_protocol():
    @middleware
    async def passthrough(request, next_call):
        return await next_call(request)

    # Non-HTTP scopes pass straight through untouched.
    for scope_type in ("lifespan", "websocket"):
        seen = []

        async def raw_app(scope, receive, send):
            seen.append(scope["type"])

        await passthrough(raw_app)({"type": scope_type}, None, None)  # type: ignore[arg-type]
        assert seen == [scope_type]

    # Stacked middleware enforces streaming backpressure and awaits post-response work.
    produced = []
    post_done = False

    async def streaming_app(scope, receive, send):
        nonlocal post_done
        await send({"type": "http.response.start", "status": 200, "headers": []})
        for idx in range(8):
            produced.append(idx)
            await send(
                {
                    "type": "http.response.body",
                    "body": f"{idx}-".encode(),
                    "more_body": idx < 7,
                }
            )
        post_done = True

    first_chunk = asyncio.Event()
    proceed = asyncio.Event()
    body_parts = []

    async def slow_send(message):
        if message["type"] == "http.response.body" and message.get("body"):
            body_parts.append(message["body"])
            if len(body_parts) == 1:
                first_chunk.set()
                await proceed.wait()

    task = asyncio.create_task(
        passthrough(passthrough(streaming_app))(
            {"type": "http", "method": "GET", "path": "/", "headers": []},
            lambda: asyncio.sleep(10, result={"type": "http.disconnect"}),
            slow_send,
        )
    )
    try:
        await asyncio.wait_for(first_chunk.wait(), timeout=2)
        await asyncio.sleep(0.02)
        assert len(produced) <= 5  # Bounded by PipeStream 1-slot per layer.
        proceed.set()
        await asyncio.wait_for(task, timeout=2)
    finally:
        if not task.done():
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
    assert b"".join(body_parts) == b"0-1-2-3-4-5-6-7-"
    assert post_done

    # Post-response errors surface from wait().
    async def post_error_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok", "more_body": False})
        raise RuntimeError("post boom")

    with pytest.raises(RuntimeError, match="post boom"):
        await _run_asgi(passthrough(post_error_app))

    # Protocol violations raise RuntimeError.
    async def no_start(scope, receive, send):
        return

    async def dup_start(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.start", "status": 200, "headers": []})

    async def body_before_start(scope, receive, send):
        await send({"type": "http.response.body", "body": b"x"})

    async def bad_type(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.unknown"})

    for bad_app in (no_start, dup_start, body_before_start, bad_type):
        with pytest.raises(RuntimeError):
            await _run_asgi(passthrough(bad_app))

    # Early abort, replaced iterable, discarded NextResponse, and send failure clean up downstream.
    cleaned = []

    async def infinite_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        try:
            while True:
                await send(
                    {"type": "http.response.body", "body": b"x", "more_body": True}
                )
        finally:
            cleaned.append("app")

    @middleware
    async def replace_iter(request, next_call):
        resp = await next_call(request)

        async def replacement():
            try:
                yield b"replaced"
            finally:
                cleaned.append("replacement")

        resp.iterable = replacement()
        return resp

    _, _, body = await _run_asgi(replace_iter(infinite_app))
    assert body == b"replaced"
    assert set(cleaned) == {"app", "replacement"}

    cleaned.clear()

    @middleware
    async def discard(request, next_call):
        await next_call(request)
        return PlainTextResponse("short")

    _, _, body = await _run_asgi(discard(infinite_app))
    assert body == b"short"
    assert cleaned == ["app"]

    cleaned.clear()

    async def failing_send(message):
        if message["type"] == "http.response.body":
            raise ConnectionResetError("client gone")

    with pytest.raises(ConnectionResetError):
        await passthrough(infinite_app)(
            {"type": "http", "method": "GET", "path": "/", "headers": []},
            lambda: asyncio.sleep(10, result={"type": "http.disconnect"}),
            failing_send,
        )
    assert cleaned == ["app"]

    # Concurrent gather(next_call, next_call) failing before start cancels sibling downstream,
    # and an escaped next_call cannot spawn downstream work after middleware cleanup.
    second_entered = asyncio.Event()
    blocked = asyncio.Event()
    gather_closed = []
    producers = []

    async def concurrent_app(scope, receive, send):
        idx = len(producers)
        producers.append(asyncio.current_task())
        try:
            if idx == 0:
                await second_entered.wait()
                raise ValueError("first failed before start")
            second_entered.set()
            await blocked.wait()
        finally:
            gather_closed.append(idx)

    @middleware
    async def gather_mw(request, next_call):
        await asyncio.gather(next_call(request), next_call(request))
        return PlainTextResponse("unreachable")

    with pytest.raises(ValueError, match="first failed before start"):
        await asyncio.wait_for(_run_asgi(gather_mw(concurrent_app)), timeout=2)
    assert len(producers) == 2 and all(t.done() for t in producers)
    assert producers[1].cancelled()
    assert sorted(gather_closed) == [0, 1]

    late_call = None

    @middleware
    async def escape_mw(request, next_call):
        nonlocal late_call
        late_call = lambda: next_call(request)  # noqa: E731
        return PlainTextResponse("done")

    async def must_not_start(scope, receive, send):
        raise AssertionError("late next_call started downstream")

    assert (await _run_asgi(escape_mw(must_not_start)))[2] == b"done"
    with pytest.raises(RuntimeError, match="after middleware cleanup"):
        await late_call()


@pytest.mark.asyncio
async def test_asgi_middleware_extensions_and_headers(tmp_path):
    target = tmp_path / "hello.txt"
    target.write_bytes(b"hello-file")

    # Downstream FileResponse / StarletteFileResponse fall back to body streaming
    # while Router scope["path_params"] still propagates back and outer extensions survive.
    seen_params = {}

    @request_response
    async def file_view(request: Request) -> Response:
        return FileResponse(str(target))

    router = Router(("/files/{name}", file_view))

    @middleware
    async def inspect_mw(request, next_call):
        resp = await next_call(request)
        seen_params.update(request.path_params)
        resp.headers["X-MW"] = "1"
        return resp

    extensions = {
        "http.response.zerocopysend": {},
        "http.response.pathsend": {},
        "tls": {"version": "1.3"},
    }
    scope = {"path": "/files/hello.txt", "extensions": extensions}
    status, headers, body = await _run_asgi(inspect_mw(router), scope=scope)
    assert status == 200
    assert body == b"hello-file"
    assert seen_params == {"name": "hello.txt"}
    assert dict(headers)[b"x-mw"] == b"1"
    assert "http.response.zerocopysend" in extensions

    # Starlette FileResponse with pathsend also falls back through middleware.
    starlette_app = StarletteFileResponse(str(target))
    status, headers, body = await _run_asgi(
        inspect_mw(starlette_app), scope={"extensions": dict(extensions)}
    )
    assert status == 200 and body == b"hello-file"

    # Repeated Set-Cookie, HTTP/2 Cookie, SendEventResponse, and filtered Headers subclasses.
    c1 = "a=1; Expires=Wed, 21 Oct 2015 07:28:00 GMT; Path=/"
    c2 = "b=2; HttpOnly"

    @request_response
    async def cookie_view(request: Request) -> Response:
        assert request.headers["cookie"] == "k1=v1; k2=v2"
        resp = PlainTextResponse("ok")
        resp.headers.append("Set-Cookie", c1)
        resp.headers.append("Set-Cookie", c2)
        return resp

    @middleware
    async def add_cookie(request, next_call):
        resp = await next_call(request)
        resp.headers.append("Set-Cookie", "mw=1")
        return resp

    _, raw_headers, body = await _run_asgi(
        add_cookie(cookie_view),
        scope={"headers": [(b"cookie", b"k1=v1"), (b"cookie", b"k2=v2")]},
    )
    assert body == b"ok"
    assert [v.decode() for k, v in raw_headers if k == b"set-cookie"] == [
        c1,
        c2,
        "mw=1",
    ]

    async def sse_gen():
        yield ServerSentEvent(data="ok")

    sse = SendEventResponse(
        sse_gen(), headers=Headers([("Set-Cookie", c1), ("Set-Cookie", c2)])
    )
    _, sse_headers, _ = await _run_asgi(sse)
    assert [v.decode() for k, v in sse_headers if k == b"set-cookie"] == [c1, c2]

    class FilteredHttpx(httpx.Headers):
        def items(self):
            return [(k, v) for k, v in super().items() if k != "x-secret"]

    class FilteredMutable(MutableHeaders):
        def items(self):
            return [(k, v) for k, v in super().items() if k != "x-secret"]

    resp = PlainTextResponse(
        "ok", headers=FilteredHttpx([("X-Secret", "drop"), ("X-Public", "keep")])
    )
    _, filtered_headers, _ = await _run_asgi(resp)
    header_keys = [k for k, _ in filtered_headers]
    assert b"x-secret" not in header_keys and b"x-public" in header_keys

    resp2 = PlainTextResponse("ok")
    resp2.headers = FilteredMutable([("X-Secret", "drop"), ("X-Public", "keep")])
    _, filtered_headers2, _ = await _run_asgi(resp2)
    header_keys2 = [k for k, _ in filtered_headers2]
    assert b"x-secret" not in header_keys2 and b"x-public" in header_keys2


@pytest.mark.asyncio
async def test_asgi_duplex_streaming():
    @middleware
    async def passthrough(request, next_call):
        return await next_call(request)

    # Duplex streaming upload + StreamResponse through @middleware without losing body frames,
    # including leading empty more_body=True preamble and non-consuming is_disconnected().
    @request_response
    async def echo_duplex(request: Request) -> Response:
        assert not await request.is_disconnected()

        async def gen():
            async for chunk in request.stream():
                if chunk:
                    yield chunk.upper()

        return StreamResponse(gen())

    _, _, body = await _run_asgi(
        passthrough(echo_duplex),
        scope={"method": "POST"},
        messages=[
            {"type": "http.request", "body": b"", "more_body": True},
            {"type": "http.request", "body": b"hel", "more_body": True},
            {"type": "http.request", "body": b"lo", "more_body": False},
        ],
    )
    assert body == b"HELLO"


@pytest.mark.asyncio
@pytest.mark.parametrize("middleware_probe", [False, True])
async def test_asgi_raw_duplex_streaming(middleware_probe):
    @middleware
    async def probe(request, next_call):
        assert not await request.is_disconnected()
        return await next_call(request)

    async def raw_duplex(scope, receive, send):
        req = Request(scope, receive, send)

        async def gen():
            yield (await req.body).upper()

        await StreamResponse(gen())(scope, receive, send)

    _, _, body = await _run_asgi(
        probe(raw_duplex) if middleware_probe else raw_duplex,
        scope={"method": "POST"},
        messages=[{"type": "http.request", "body": b"raw", "more_body": False}],
    )
    assert body == b"RAW"

    if middleware_probe:

        @middleware
        async def probe_disconnected(request, next_call):
            assert await request.is_disconnected()
            return await next_call(request)

        @request_response
        async def read_body(request: Request) -> Response:
            await request.body
            return PlainTextResponse("unreachable")

        with pytest.raises(ClientDisconnect):
            await _run_asgi(
                probe_disconnected(read_body),
                scope={"method": "POST"},
                messages=[{"type": "http.disconnect"}],
            )


@pytest.mark.asyncio
async def test_asgi_middleware_sse_disconnect():
    @middleware
    async def passthrough(request, next_call):
        return await next_call(request)

    var: ContextVar[str] = ContextVar("asgi_stream_var", default="unset")
    stream_cleaned = asyncio.Event()
    chunks_sent = []

    @request_response
    async def sse_view(request: Request) -> Response:
        async def gen():
            try:
                assert var.get() == "outer"
                with anyio.CancelScope():
                    idx = 0
                    while True:
                        yield ServerSentEvent(data=str(idx))
                        idx += 1
                        await asyncio.sleep(0)
            except (asyncio.CancelledError, GeneratorExit):
                await asyncio.sleep(0)
                stream_cleaned.set()
                raise

        return SendEventResponse(gen(), ping_interval=0.05)

    async def receive():
        pytest.fail("Streaming responses should not read from receive()")

    async def capture_send(message):
        if len(chunks_sent) == 2:
            raise ConnectionResetError("client disconnected")
        if message["type"] == "http.response.body" and message.get("body"):
            chunks_sent.append(message["body"])

    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.5"},
        "method": "GET",
        "path": "/",
        "headers": [],
    }

    token = var.set("outer")
    try:
        with pytest.raises(ConnectionResetError, match="client disconnected"):
            await asyncio.wait_for(
                passthrough(sse_view)(scope, receive, capture_send), timeout=2
            )
    finally:
        var.reset(token)
    assert stream_cleaned.is_set()
    assert len(chunks_sent) == 2

    # Idle SSE waiting on ping_interval also cancels and cleans up deterministically.
    idle_cleaned = asyncio.Event()
    idle_chunks = []

    @request_response
    async def idle_sse_view(request: Request) -> Response:
        async def gen():
            try:
                assert var.get() == "outer"
                with anyio.CancelScope():
                    yield ServerSentEvent(data="0")
                    await asyncio.Future()
            except (asyncio.CancelledError, GeneratorExit):
                await asyncio.sleep(0)
                idle_cleaned.set()
                raise

        return SendEventResponse(gen(), ping_interval=0.01)

    async def fail_on_ping(message):
        if message["type"] == "http.response.body" and message.get("body"):
            if message["body"] == b": ping\n\n":
                raise ConnectionResetError("client disconnected on ping")
            idle_chunks.append(message["body"])

    token = var.set("outer")
    try:
        with pytest.raises(ConnectionResetError, match="client disconnected on ping"):
            await asyncio.wait_for(
                passthrough(idle_sse_view)(scope, receive, fail_on_ping), timeout=2
            )
    finally:
        var.reset(token)
    assert idle_cleaned.is_set()
    assert idle_chunks == [b"data: 0\n\n"]

    # Downstream send() on an already-closed middleware pipe raises OSError (ASGI 2.5).
    downstream_errors: list[BaseException] = []

    async def ignore_cancel_app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200, "headers": []})
        try:
            while True:
                await send(
                    {"type": "http.response.body", "body": b"x", "more_body": True}
                )
        except asyncio.CancelledError:
            try:
                await send(
                    {"type": "http.response.body", "body": b"late", "more_body": True}
                )
            except BaseException as exc:
                downstream_errors.append(exc)
                raise

    seen = 0

    async def fail_second_chunk(message):
        nonlocal seen
        if message["type"] == "http.response.body" and message.get("body"):
            if seen == 1:
                raise ConnectionResetError("outer disconnect")
            seen += 1

    with pytest.raises(ConnectionResetError, match="outer disconnect"):
        await asyncio.wait_for(
            passthrough(ignore_cancel_app)(scope, receive, fail_second_chunk), timeout=2
        )
    assert len(downstream_errors) == 1
    assert isinstance(downstream_errors[0], ConnectionResetError)


@pytest.mark.asyncio
async def test_asgi_middleware_tcp_disconnect():
    @middleware
    async def passthrough(request, next_call):
        return await next_call(request)

    tcp_cleaned = asyncio.Event()
    peer_closed = asyncio.Event()
    send_failed = asyncio.Event()

    @request_response
    async def tcp_stream(request: Request) -> Response:
        prefix = await request.body

        async def gen():
            try:
                yield prefix + b":1\n"
                await peer_closed.wait()
                yield b"2\n"
                await asyncio.Future()
            finally:
                tcp_cleaned.set()

        return StreamResponse(gen())

    app = passthrough(tcp_stream)

    async def handle_conn(
        reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        conn = h11.Connection(h11.SERVER)
        in_queue: asyncio.Queue[Message] = asyncio.Queue()

        async def pump() -> None:
            try:
                while True:
                    event = conn.next_event()
                    if event is h11.NEED_DATA:
                        data = await reader.read(4096)
                        conn.receive_data(data)
                        if not data:
                            return
                    elif isinstance(event, h11.Data):
                        await in_queue.put(
                            {
                                "type": "http.request",
                                "body": bytes(event.data),
                                "more_body": True,
                            }
                        )
                    elif isinstance(event, h11.EndOfMessage):
                        await in_queue.put(
                            {"type": "http.request", "body": b"", "more_body": False}
                        )
            except (ConnectionError, h11.RemoteProtocolError):
                pass
            finally:
                peer_closed.set()
                in_queue.put_nowait({"type": "http.disconnect"})

        # Wait for Request event first.
        while True:
            ev = conn.next_event()
            if isinstance(ev, h11.Request):
                req_ev = ev
                break
            conn.receive_data(await reader.read(4096))

        pump_task = asyncio.create_task(pump())
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.5"},
            "http_version": "1.1",
            "method": req_ev.method.decode(),
            "path": req_ev.target.decode(),
            "headers": list(req_ev.headers),
        }

        async def send(message: Message) -> None:
            if peer_closed.is_set():
                raise ConnectionResetError("TCP peer closed")
            if message["type"] == "http.response.start":
                writer.write(
                    conn.send(
                        h11.Response(
                            status_code=message["status"],
                            headers=message.get("headers", []),
                        )
                    )
                )
            elif message["type"] == "http.response.body":
                if message.get("body"):
                    writer.write(conn.send(h11.Data(data=message["body"])))
                if not message.get("more_body", False):
                    writer.write(conn.send(h11.EndOfMessage()))
            await writer.drain()

        try:
            try:
                await app(scope, in_queue.get, send)
            finally:
                pump_task.cancel()
                writer.close()
                await asyncio.gather(
                    pump_task, writer.wait_closed(), return_exceptions=True
                )
        except ConnectionResetError:
            send_failed.set()

    server = await asyncio.start_server(handle_conn, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            b"POST / HTTP/1.1\r\nHost: localhost\r\nContent-Length: 2\r\n\r\nhi"
        )
        await writer.drain()
        try:
            data = await asyncio.wait_for(reader.readuntil(b"hi:1\n"), timeout=2)
            assert b"HTTP/1.1 200" in data
        finally:
            writer.close()
            await writer.wait_closed()
        await asyncio.wait_for(send_failed.wait(), timeout=2)
        assert tcp_cleaned.is_set()
    finally:
        server.close()
        await server.wait_closed()
