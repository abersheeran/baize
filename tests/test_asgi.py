import asyncio
import gc
import json
import os
import subprocess
import sys
import tempfile
from contextvars import ContextVar
from functools import partial
from inspect import cleandoc
from pathlib import Path
from types import MappingProxyType
from typing import AsyncGenerator, Awaitable, Callable, Type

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
    NextRequest,
    NextResponse,
    Pages,
    PipeStream,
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
    middleware,
    request_response,
    send_http_body,
    send_http_start,
    share_receive,
    websocket_session,
)
from baize.asgi import responses as asgi_responses
from baize.datastructures import FormData, Headers, UploadFile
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


@middleware
async def asgi_passthrough(request, next_call):
    return await next_call(request)


@pytest.fixture
def asgi_exchange():
    messages = []

    async def receive():
        pytest.fail("Unexpected receive()")

    async def send(message):
        messages.append(message)

    return {"type": "http"}, receive, send, messages


@pytest.mark.asyncio
@pytest.mark.parametrize("layers", [1, 3])
@pytest.mark.parametrize(
    ("scope_type", "incoming", "outgoing"),
    [
        ("lifespan", "lifespan.startup", "lifespan.startup.complete"),
        ("websocket", "websocket.connect", "websocket.accept"),
    ],
)
async def test_asgi_middleware_passes_through_non_http(
    layers, scope_type, incoming, outgoing
):
    scope = {"type": scope_type}
    messages = []

    async def receive():
        return {"type": incoming}

    async def send(message):
        messages.append(message)

    async def app(inner_scope, inner_receive, inner_send):
        assert inner_scope is scope
        assert inner_receive is receive
        assert inner_send is send
        assert await inner_receive() == {"type": incoming}
        await inner_send({"type": outgoing})

    @middleware
    async def http_only(request, next_call):
        pytest.fail("HTTP middleware ran for a non-HTTP scope")

    for _ in range(layers):
        app = http_only(app)
    await asyncio.wait_for(app(scope, receive, send), timeout=3)
    assert messages == [{"type": outgoing}]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "extensions", [None, MappingProxyType({"tls": {}}), ["http.response.debug"]]
)
async def test_stacked_asgi_middleware_preserves_scope_context_and_receive(
    asgi_exchange, extensions
):
    scope, _, send, messages = asgi_exchange
    scope["delete_me"] = True
    if extensions is not None:
        scope["extensions"] = extensions
    context = ContextVar("middleware_context")
    request_chunks = iter([b"first", b"second", b"last"])
    received = []

    async def receive():
        await asyncio.sleep(0)
        chunk = next(request_chunks)
        received.append(chunk)
        return {"type": "http.request", "body": chunk, "more_body": chunk != b"last"}

    @middleware
    async def mutate(request, next_call):
        request["added"] = True
        del request["delete_me"]
        token = context.set("from middleware")
        try:
            return await next_call(request)
        finally:
            context.reset(token)

    async def app(inner_scope, receive, send):
        assert type(inner_scope) is dict
        assert inner_scope is scope
        assert inner_scope.get("extensions") is extensions
        assert inner_scope.copy()["added"] is True
        assert "delete_me" not in inner_scope
        assert context.get() == "from middleware"
        await send_http_start(send, 201, [(b"x-latin1", b"caf\xe9")])
        while True:
            message = await receive()
            await send_http_body(send, message["body"], more_body=message["more_body"])
            if not message["more_body"]:
                break

    wrapped = mutate(asgi_passthrough(asgi_passthrough(app)))
    await asyncio.wait_for(wrapped(scope, receive, send), timeout=3)
    assert received == [b"first", b"second", b"last"]
    assert messages[0] == {
        "type": "http.response.start",
        "status": 201,
        "headers": [(b"x-latin1", b"caf\xe9")],
    }
    assert [message["body"] for message in messages[1:]] == received + [b""]
    assert messages[-1]["more_body"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("layers", [1, 3])
@pytest.mark.parametrize("kind", ["stream", "file", "events"])
async def test_asgi_middleware_streaming_responses(tmp_path, monkeypatch, layers, kind):
    chunks = [b"first", b"second", b"last"]
    opened = []
    closed = []

    async def generate():
        for chunk in chunks:
            yield chunk

    async def events():
        for chunk in chunks:
            yield ServerSentEvent(data=chunk.decode())

    if kind == "file":
        open_for_sendfile = asgi_responses.open_for_sendfile
        run_in_threadpool = asgi_responses.run_in_threadpool

        async def track_open(path):
            fd = await open_for_sendfile(path)
            opened.append(fd)
            return fd

        async def track_close(func, *args):
            if func is os.close:
                await asyncio.sleep(0)
                result = await run_in_threadpool(func, *args)
                closed.append(args[0])
                return result
            return await run_in_threadpool(func, *args)

        monkeypatch.setattr(asgi_responses, "open_for_sendfile", track_open)
        monkeypatch.setattr(asgi_responses, "run_in_threadpool", track_close)
        filepath = tmp_path / "middleware.txt"
        filepath.write_bytes(b"".join(chunks))
        app = FileResponse(str(filepath), chunk_size=3)
    elif kind == "events":
        app = SendEventResponse(events())
    else:
        app = StreamResponse(generate())

    for _ in range(layers):
        app = asgi_passthrough(app)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app), base_url="http://testServer/"
    ) as client:
        response = await asyncio.wait_for(client.get("/"), timeout=3)
    assert response.status_code == 200
    if kind == "events":
        assert response.content == b"".join(
            b"data: " + chunk + b"\n\n" for chunk in chunks
        )
    else:
        assert response.content == b"".join(chunks)
    if kind == "file":
        assert len(opened) == 1
        assert closed == opened


@pytest.mark.asyncio
@pytest.mark.parametrize("wrap", ["direct", "render_stream", "iterable"])
@pytest.mark.parametrize("post_error", [False, True])
async def test_asgi_middleware_waits_for_post_response_work(
    asgi_exchange, wrap, post_error
):
    scope, _, capture, messages = asgi_exchange
    final_sent = asyncio.Event()
    background_done = asyncio.Event()

    async def send(message):
        await capture(message)
        if message["type"] == "http.response.body" and not message["more_body"]:
            final_sent.set()

    async def receive():
        await final_sent.wait()
        return {"type": "http.disconnect"}

    async def app(scope, receive, send):
        await send_http_start(send, 200, [])
        await send_http_body(send, b"one", more_body=True)
        await send_http_body(send, b"two")
        await final_sent.wait()
        await asyncio.sleep(0)
        background_done.set()
        if post_error:
            raise ValueError("post-response failure")

    @middleware
    async def stream(request, next_call):
        response = await next_call(request)
        if wrap == "direct":
            return response
        iterable = (
            response.render_stream() if wrap == "render_stream" else response.iterable
        )
        return StreamResponse(iterable)

    completion = asyncio.wait_for(stream(app)(scope, receive, send), timeout=3)
    if post_error:
        with pytest.raises(ValueError, match="post-response failure"):
            await completion
    else:
        await completion
    assert background_done.is_set()
    assert [message["body"] for message in messages[1:]] == [b"one", b"two", b""]
    assert messages[-1]["more_body"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("source", ["render_stream", "iterable"])
async def test_asgi_middleware_transform_breaks_early(asgi_exchange, source):
    scope, _, send, messages = asgi_exchange
    producer_closed = asyncio.Event()

    async def receive():
        await asyncio.Future()

    async def app(scope, receive, send):
        try:
            await send_http_start(send, 200, [])
            while True:
                await send_http_body(send, b"chunk", more_body=True)
        finally:
            producer_closed.set()

    @middleware
    async def transform(request, next_call):
        response = await next_call(request)
        iterable = (
            response.render_stream() if source == "render_stream" else response.iterable
        )

        async def first_chunk():
            async for chunk in iterable:
                yield chunk.upper()
                break

        return StreamResponse(first_chunk())

    await asyncio.wait_for(transform(app)(scope, receive, send), timeout=3)
    assert producer_closed.is_set()
    assert [message["body"] for message in messages[1:]] == [b"CHUNK", b""]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "mode", ["catch", "propagate", "midstream", "no_start", "no_final"]
)
async def test_asgi_middleware_response_errors(asgi_exchange, mode):
    scope, receive, send, messages = asgi_exchange
    error = ValueError("app failed")

    async def app(scope, receive, send):
        if mode == "no_start":
            return
        if mode in {"catch", "propagate"}:
            raise error
        await send_http_start(send, 200, [])
        await send_http_body(send, b"first", more_body=True)
        await send_http_body(send, b"buffered", more_body=True)
        if mode == "midstream":
            raise error

    @middleware
    async def handle(request, next_call):
        try:
            return await next_call(request)
        except ValueError as exc:
            if mode != "catch":
                raise
            assert exc is error
            return PlainTextResponse("caught", 500)

    completion = asyncio.wait_for(handle(app)(scope, receive, send), timeout=3)
    if mode == "no_start":
        with pytest.raises(RuntimeError, match="without sending 'http.response.start'"):
            await completion
        assert messages == []
    elif mode in {"propagate", "midstream"}:
        with pytest.raises(ValueError) as raised:
            await completion
        assert raised.value is error
        if mode == "propagate":
            assert messages == []
        else:
            assert [message["body"] for message in messages[1:]] == [
                b"first",
                b"buffered",
            ]
            assert all(message["more_body"] for message in messages[1:])
    else:
        await completion
        assert messages[-1]["more_body"] is False
        if mode == "catch":
            assert messages[0]["status"] == 500
            assert messages[-1]["body"] == b"caught"
        else:
            assert [message["body"] for message in messages[1:]] == [
                b"first",
                b"buffered",
                b"",
            ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "violation", ["body_before_start", "duplicate_start", "body_after_end"]
)
async def test_asgi_middleware_rejects_invalid_message_order(asgi_exchange, violation):
    scope, receive, send, messages = asgi_exchange

    async def app(scope, receive, send):
        if violation != "body_before_start":
            await send_http_start(send, 200, [])
            if violation == "duplicate_start":
                await send_http_start(send, 200, [])
            await send_http_body(send, b"body")
        await send_http_body(send, b"unexpected")

    with pytest.raises(RuntimeError):
        await asyncio.wait_for(asgi_passthrough(app)(scope, receive, send), timeout=3)
    if violation == "body_before_start":
        assert messages == []
    elif violation == "duplicate_start":
        assert len(messages) == 1
    else:
        assert [message["body"] for message in messages[1:]] == [b"body", b""]


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["replace", "handler_error", "post_error"])
async def test_asgi_middleware_closes_other_responses(asgi_exchange, outcome):
    scope, _, send, messages = asgi_exchange
    closed = []

    async def receive():
        await asyncio.Future()

    async def app(scope, receive, send):
        number = scope["call"]
        try:
            await send_http_start(send, 200, [])
            if outcome == "post_error" and number == 1:
                await send_http_body(send, b"first")
                raise ValueError("post-response failure")
            await send_http_body(send, b"discarded", more_body=number == 1)
            await asyncio.Future()
        finally:
            closed.append(number)

    @middleware
    async def handle(request, next_call):
        request["call"] = 1
        first = await next_call(request)
        request["call"] = 2
        await next_call(request)
        if outcome == "post_error":
            return StreamResponse(first.iterable)
        if outcome == "handler_error":
            raise ValueError("handler failure")
        return PlainTextResponse("replacement")

    completion = asyncio.wait_for(handle(app)(scope, receive, send), timeout=3)
    if outcome == "replace":
        await completion
        assert messages[-1]["body"] == b"replacement"
    else:
        with pytest.raises(ValueError, match="failure"):
            await completion
    assert sorted(closed) == [1, 2]


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["before_start", "midstream", "post_response"])
async def test_asgi_middleware_cancels_inner_app(asgi_exchange, phase):
    scope, receive, capture, _ = asgi_exchange
    blocked = asyncio.Event()
    closed = asyncio.Event()

    async def send(message):
        await capture(message)
        if message["type"] == "http.response.body" and (
            phase == "midstream" or not message["more_body"]
        ):
            blocked.set()

    async def app(scope, receive, send):
        try:
            if phase == "before_start":
                blocked.set()
            else:
                await send_http_start(send, 200, [])
                await send_http_body(send, b"body", more_body=phase == "midstream")
            await asyncio.Future()
        finally:
            closed.set()

    task = asyncio.create_task(asgi_passthrough(app)(scope, receive, send))
    try:
        await asyncio.wait_for(blocked.wait(), timeout=3)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=3)
    assert closed.is_set()


@pytest.mark.asyncio
@pytest.mark.parametrize("wrap", ["direct", "render_stream", "iterable"])
async def test_asgi_middleware_propagates_inner_self_cancellation(asgi_exchange, wrap):
    scope, _, send, messages = asgi_exchange

    async def receive():
        await asyncio.Future()

    async def app(scope, receive, send):
        await send_http_start(send, 200, [])
        await send_http_body(send, b"partial", more_body=True)
        raise asyncio.CancelledError

    @middleware
    async def wrap_response(request, next_call):
        response = await next_call(request)
        if wrap == "direct":
            return response
        iterable = (
            response.render_stream() if wrap == "render_stream" else response.iterable
        )
        return StreamResponse(iterable)

    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(wrap_response(app)(scope, receive, send), timeout=3)
    assert [message["body"] for message in messages[1:]] == [b"partial"]
    assert all(message["more_body"] for message in messages[1:])


@pytest.mark.asyncio
async def test_asgi_middleware_sse_disconnect(asgi_exchange):
    scope, _, capture, messages = asgi_exchange
    first_sent = asyncio.Event()
    generator_closed = asyncio.Event()
    receive_calls = 0

    async def receive():
        nonlocal receive_calls
        receive_calls += 1
        await first_sent.wait()
        return {"type": "http.disconnect"}

    async def send(message):
        await capture(message)
        if message.get("body") == b"data: first\n\n":
            first_sent.set()

    async def events():
        try:
            yield ServerSentEvent(data="first")
            await asyncio.Future()
        finally:
            generator_closed.set()

    app = SendEventResponse(events(), ping_interval=0.01)
    wrapped = asgi_passthrough(asgi_passthrough(asgi_passthrough(app)))
    await asyncio.wait_for(wrapped(scope, receive, send), timeout=3)
    await asyncio.wait_for(generator_closed.wait(), timeout=3)
    assert first_sent.is_set()
    assert receive_calls == 1
    assert messages[-1]["more_body"] is False


@pytest.mark.asyncio
async def test_asgi_next_response_from_app_and_constructor(asgi_exchange):
    scope, receive, send, messages = asgi_exchange

    class CustomResponse(NextResponse):
        def __init__(self, iterable, status_code=200, headers=None):
            assert status_code == 202
            assert headers["x-test"] == "value"
            super().__init__(iterable, status_code, headers)

    async def app(scope, receive, send):
        await send_http_start(send, 202, [(b"x-test", b"value")])
        await send_http_body(send, b"first", more_body=True)
        await send_http_body(send, b"second")

    response = await asyncio.wait_for(
        CustomResponse.from_app(app, NextRequest(scope, receive, send)), timeout=3
    )
    assert isinstance(response, CustomResponse)
    assert response.status_code == 202
    assert response.headers["x-test"] == "value"
    await asyncio.wait_for(response(scope, receive, send), timeout=3)
    assert [message["body"] for message in messages[1:]] == [b"first", b"second", b""]
    await response.aclose()
    await response.aclose()

    closed = asyncio.Event()

    async def generate():
        try:
            yield b"chunk"
        finally:
            closed.set()

    response = NextResponse(generate(), 202, {"x-test": "value"})
    stream = response.render_stream()
    assert await stream.__anext__() == b"chunk"
    await stream.aclose()
    assert closed.is_set()


@pytest.mark.asyncio
async def test_asgi_next_response_constructor_failure_closes_producer(asgi_exchange):
    scope, receive, send, _ = asgi_exchange
    producer = None
    cleaned = asyncio.Event()
    error = ValueError("response construction failed")

    class BrokenResponse(NextResponse):
        def __init__(self, iterable, status_code=200, headers=None):
            raise error

    async def app(scope, receive, send):
        nonlocal producer
        producer = asyncio.current_task()
        try:
            await send_http_start(send, 202, [])
            await asyncio.Future()
        finally:
            cleaned.set()

    try:
        with pytest.raises(ValueError) as raised:
            await asyncio.wait_for(
                BrokenResponse.from_app(app, NextRequest(scope, receive, send)),
                timeout=3,
            )
        assert raised.value is error
        assert cleaned.is_set()
        assert producer.cancelled()
    finally:
        if producer is not None and not producer.done():
            producer.cancel()
            await asyncio.gather(producer, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("first_chunk", [b"", b"first"])
async def test_asgi_pipe_stream_eof_and_backpressure(first_chunk):
    pipe = PipeStream()
    await pipe.push(first_chunk)
    producer = asyncio.create_task(pipe.push(b"second"))
    await asyncio.sleep(0)
    assert not producer.done()
    assert await pipe.__anext__() == first_chunk
    await asyncio.wait_for(producer, timeout=3)
    await asyncio.wait_for(pipe.push_eof(), timeout=3)
    assert await pipe.__anext__() == b"second"
    with pytest.raises(StopAsyncIteration):
        await pipe.__anext__()
    with pytest.raises(RuntimeError, match=r"Cannot push chunk after push EOF\."):
        await pipe.push(b"third")

    pipe = PipeStream()
    consumer = asyncio.create_task(pipe.__anext__())
    await asyncio.sleep(0)
    assert not consumer.done()
    await pipe.push_eof()
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(consumer, timeout=3)


@pytest.mark.asyncio
async def test_asgi_pipe_stream_error_and_close():
    pipe = PipeStream()
    await pipe.push(b"buffered")
    error = ValueError("producer failed")
    pipe.set_exception(error)
    assert await pipe.__anext__() == b"buffered"
    with pytest.raises(ValueError) as raised:
        await pipe.__anext__()
    assert raised.value is error

    pipe = PipeStream()
    await pipe.push(b"buffered")
    producer = asyncio.create_task(pipe.push(b"blocked"))
    await asyncio.sleep(0)
    assert not producer.done()
    pipe.close()
    await asyncio.wait_for(producer, timeout=3)

    pipe = PipeStream()
    consumer = asyncio.create_task(pipe.__anext__())
    await asyncio.sleep(0)
    assert not consumer.done()
    pipe.close()
    with pytest.raises(StopAsyncIteration):
        await asyncio.wait_for(consumer, timeout=3)


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["close", "error"])
async def test_asgi_pipe_stream_discarded_push_yields_to_event_loop(stop):
    pipe = PipeStream()
    if stop == "close":
        pipe.close()
    else:
        pipe.set_exception(ValueError("producer failed"))
    producer = asyncio.create_task(pipe.push(b"discarded"))
    await asyncio.sleep(0)
    assert not producer.done()
    await asyncio.wait_for(producer, timeout=3)


def test_asgi_middleware_early_close_infinite_stream():
    script = cleandoc("""
        import asyncio

        from baize.asgi import PlainTextResponse, middleware, send_http_body, send_http_start

        class Wrapper:
            def __init__(self, source):
                self.source = source

            def __aiter__(self):
                return self.source

            async def aclose(self):
                await asyncio.sleep(0)

        async def app(scope, receive, send):
            await send_http_start(send, 200, [])
            while True:
                await send_http_body(send, b"chunk", more_body=True)

        @middleware
        async def truncate(request, next_call):
            response = await next_call(request)
            response.iterable = Wrapper(response.iterable)
            stream = response.render_stream()
            try:
                assert await stream.__anext__() == b"chunk"
            finally:
                await stream.aclose()
            return PlainTextResponse("done")

        async def main():
            messages = []

            async def receive():
                raise AssertionError("unexpected receive")

            async def send(message):
                messages.append(message)

            await truncate(app)({"type": "http"}, receive, send)
            assert messages[0]["status"] == 200
            assert [message["body"] for message in messages[1:]] == [b"done"]

        asyncio.run(main())
    """)
    completion = subprocess.run(
        [sys.executable, "-c", script],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        timeout=5,
    )
    assert completion.returncode == 0, completion.stderr.decode()


@pytest.mark.asyncio
async def test_asgi_middleware_early_close_prevents_app_side_effects(asgi_exchange):
    scope, receive, send, messages = asgi_exchange
    side_effect = False
    children = []
    cancelled_at_close = []

    async def app(scope, receive, send):
        nonlocal side_effect
        children.append(asyncio.current_task())
        await send_http_start(send, 200, [])
        for chunk in (b"one", b"two", b"three"):
            await send_http_body(send, chunk, more_body=True)
        await send_http_body(send)
        side_effect = True

    class Wrapper:
        def __init__(self, source):
            self.source = source

        def __aiter__(self):
            return self.source

        async def aclose(self):
            cancelled_at_close.append(children[0].cancelled())
            await asyncio.sleep(0)

    @middleware
    async def truncate(request, next_call):
        response = await next_call(request)
        response.iterable = Wrapper(response.iterable)
        stream = response.render_stream()
        try:
            assert await stream.__anext__() == b"one"
        finally:
            await stream.aclose()
        return PlainTextResponse("done")

    await asyncio.wait_for(truncate(app)(scope, receive, send), timeout=3)
    assert cancelled_at_close == [True]
    assert not side_effect
    assert [message["body"] for message in messages[1:]] == [b"done"]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["replace_response", "replace_iterable"])
@pytest.mark.parametrize("cancel", ["timeout", "explicit"])
async def test_asgi_cancellation_during_replaced_response_cleanup(
    asgi_exchange, mode, cancel
):
    scope, receive, send, messages = asgi_exchange
    cleaning = asyncio.Event()
    cleaned = asyncio.Event()
    children = []

    async def app(scope, receive, send):
        children.append(asyncio.current_task())
        try:
            await send_http_start(send, 200, [])
            await send_http_body(send, b"one", more_body=True)
            await send_http_body(send, b"two", more_body=False)
        finally:
            cleaning.set()
            try:
                await asyncio.sleep(0.2)
            finally:
                cleaned.set()

    async def replacement():
        yield b"replacement"

    @middleware
    async def replace(request, next_call):
        response = await next_call(request)
        if mode == "replace_response":
            return PlainTextResponse("replacement")
        response.iterable = replacement()
        return response

    task = asyncio.create_task(replace(app)(scope, receive, send))
    await asyncio.wait_for(cleaning.wait(), timeout=3)
    if cancel == "timeout":
        with pytest.raises(asyncio.TimeoutError):
            await asyncio.wait_for(task, timeout=0.05)
    else:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=3)
    assert cleaned.is_set()
    assert len(children) == 1
    assert children[0].cancelled()
    if mode == "replace_iterable":
        assert messages[1:] == [
            {"type": "http.response.body", "body": b"replacement", "more_body": True}
        ]
    else:
        assert messages[1:] == [
            {"type": "http.response.body", "body": b"replacement", "more_body": False}
        ]


@pytest.mark.parametrize("error_type", [ValueError, KeyboardInterrupt, SystemExit])
def test_asgi_pre_start_cancellation_cleanup_error_not_leaked(
    asgi_exchange, error_type
):
    scope, receive, send, _ = asgi_exchange
    error = error_type("pre-start cleanup failed")
    loop_exceptions = []

    async def run():
        started = asyncio.Event()

        async def app(scope, receive, send):
            started.set()
            try:
                await asyncio.Future()
            finally:
                raise error

        task = asyncio.create_task(
            NextResponse.from_app(app, NextRequest(scope, receive, send))
        )
        await asyncio.wait_for(started.wait(), timeout=3)
        task.cancel()
        expected = asyncio.CancelledError if error_type is ValueError else error_type
        with pytest.raises(expected) as raised:
            await task
        if error_type is not ValueError:
            assert raised.value is error

    loop = asyncio.new_event_loop()
    loop.set_exception_handler(lambda _loop, ctx: loop_exceptions.append(ctx))
    completion = loop.create_task(run())
    try:
        while not completion.done():
            try:
                loop.run_until_complete(completion)
            except (KeyboardInterrupt, SystemExit) as exc:
                assert exc is error
    finally:
        gc.collect()
        loop.close()
    assert loop_exceptions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("drain", [False, True])
async def test_asgi_cancellation_during_custom_iterable_close(asgi_exchange, drain):
    scope, receive, send, messages = asgi_exchange
    closing = asyncio.Event()
    children = []
    responses = []
    close_calls = []

    async def app(scope, receive, send):
        children.append(asyncio.current_task())
        await send_http_start(send, 200, [])
        await send_http_body(send, b"body", more_body=not drain)
        await asyncio.Future()

    class Replacement:
        def __init__(self, source):
            self.source = source

        def __aiter__(self):
            return self.source

        async def aclose(self):
            close_calls.append(True)
            closing.set()
            await asyncio.Future()

    @middleware
    async def replace(request, next_call):
        response = await next_call(request)
        responses.append(response)
        response.iterable = Replacement(response.iterable)
        if not drain:
            await response.aclose()
        return response

    task = asyncio.create_task(replace(app)(scope, receive, send))
    try:
        await asyncio.wait_for(closing.wait(), timeout=3)
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=3)
    assert len(children) == 1
    assert children[0].cancelled()
    assert responses[0]._pipe._closed
    assert close_calls == [True]
    assert [message["body"] for message in messages[1:]] == ([b"body"] if drain else [])
    assert all(message["more_body"] for message in messages[1:])


@pytest.mark.asyncio
async def test_asgi_cancellation_closes_all_next_responses(asgi_exchange):
    scope, receive, send, messages = asgi_exchange
    cleaning = asyncio.Event()
    children = []
    closed = []

    async def app(scope, receive, send):
        index = len(children)
        children.append(asyncio.current_task())
        try:
            await send_http_start(send, 200, [])
            await asyncio.Future()
        finally:
            try:
                if index == 0:
                    cleaning.set()
                    await asyncio.Future()
            finally:
                closed.append(index)

    @middleware
    async def discard(request, next_call):
        for _ in range(3):
            await next_call(request)
        raise ValueError("handler failed")

    task = asyncio.create_task(discard(app)(scope, receive, send))
    try:
        await asyncio.wait_for(cleaning.wait(), timeout=3)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, timeout=3)
        assert sorted(closed) == [0, 1, 2]
        assert len(children) == 3
        assert all(child.cancelled() for child in children)
        assert messages == []
    finally:
        for pending in [task, *children]:
            if not pending.done():
                pending.cancel()
        await asyncio.gather(task, *children, return_exceptions=True)


@pytest.mark.parametrize("error_type", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("mode", ["direct", "multiple", "discard"])
def test_asgi_abort_propagates_child_base_exception(asgi_exchange, error_type, mode):
    scope, receive, send, _ = asgi_exchange
    error = error_type("child cleanup failed")
    children = []
    closed = []
    responses = []

    async def app(scope, receive, send):
        index = len(children)
        children.append(asyncio.current_task())
        try:
            await send_http_start(send, 200, [])
            if mode == "discard":
                await send_http_body(send, b"partial", more_body=True)
                raise error
            await asyncio.Future()
        finally:
            closed.append(index)
            if mode != "discard" and index == 0:
                raise error

    @middleware
    async def replace(request, next_call):
        if mode == "multiple":
            for _ in range(3):
                responses.append(await next_call(request))
            raise ValueError("handler failed")
        responses.append(await next_call(request))
        return PlainTextResponse("replacement")

    async def abort():
        try:
            with pytest.raises(error_type) as raised:
                if mode == "direct":
                    request = NextRequest(scope, receive, send)
                    response = await NextResponse.from_app(app, request)
                    responses.append(response)
                    await response.aclose()
                else:
                    await replace(app)(scope, receive, send)
            assert raised.value is error
            assert len(children) == (3 if mode == "multiple" else 1)
            assert closed == list(range(len(children)))
            assert children[0].done()
            assert all(child.cancelled() for child in children[1:])
            assert all(response._pipe._closed for response in responses)
        finally:
            for child in children:
                if not child.done():
                    child.cancel()
            await asyncio.gather(*children, return_exceptions=True)

    # asyncio also raises these two task exceptions into the loop runner.
    loop = asyncio.new_event_loop()
    completion = loop.create_task(abort())
    try:
        while not completion.done():
            try:
                loop.run_until_complete(completion)
            except error_type as exc:
                assert exc is error
        completion.result()
    finally:
        loop.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("layers", [1, 3])
@pytest.mark.parametrize(
    "kind", ["full", "single_range", "multi_range", "empty", "head"]
)
async def test_asgi_middleware_baize_file_response_falls_back_to_body(
    asgi_exchange, tmp_path, monkeypatch, layers, kind
):
    scope, receive, capture, messages = asgi_exchange
    zerocopy = {}
    tls = {"client": "ok"}
    extensions = {"http.response.zerocopysend": zerocopy, "tls": tls}
    path_params = {"name": "body.txt"}
    final_sent = asyncio.Event()
    ranges = {"single_range": b"bytes=3-10", "multi_range": b"bytes=0-2,65534-65538"}
    scope.update(
        method="HEAD" if kind == "head" else "GET",
        headers=[(b"range", ranges[kind])] if kind in ranges else [],
        extensions=extensions,
        remove_before_start=True,
        remove_after_end=True,
        outer_deleted=True,
    )
    data = b"" if kind == "empty" else bytes(range(251)) * 600
    path = tmp_path / "body.txt"
    path.write_bytes(data)
    file_response = FileResponse(str(path), content_type="text/plain", chunk_size=65536)
    opened = []
    closed = []
    open_for_sendfile = asgi_responses.open_for_sendfile
    run_in_threadpool = asgi_responses.run_in_threadpool

    async def track_open(path):
        fd = await open_for_sendfile(path)
        opened.append(fd)
        return fd

    async def track_close(func, *args):
        result = await run_in_threadpool(func, *args)
        if func is os.close:
            closed.append(args[0])
        return result

    monkeypatch.setattr(asgi_responses, "open_for_sendfile", track_open)
    monkeypatch.setattr(asgi_responses, "run_in_threadpool", track_close)

    async def send(message):
        await capture(message)
        if message.get("more_body") is False:
            final_sent.set()

    async def app(inner_scope, receive, send):
        assert inner_scope is not scope
        assert inner_scope["extensions"] == {"tls": tls}
        assert inner_scope["extensions"]["tls"] is tls
        inner_scope["mutated_by_app"] = True
        inner_scope["path_params"] = path_params
        del inner_scope["remove_before_start"]
        await file_response(inner_scope, receive, send)
        await final_sent.wait()
        inner_scope["mutated_after_end"] = True
        del inner_scope["remove_after_end"]
        inner_scope["extensions"] = {"inner_only": {}}

    @middleware
    async def mutate(request, next_call):
        response = await next_call(request)
        assert request["mutated_by_app"] is True
        assert request["path_params"] is path_params
        assert "remove_before_start" not in request
        if request._scope is scope:
            assert request["extensions"] is extensions
            request["path_params"] = {"name": "outer"}
            request["remove_before_start"] = "restored"
            del request["outer_deleted"]
        return response

    for _ in range(layers):
        app = mutate(app)
    await asyncio.wait_for(app(scope, receive, send), timeout=3)
    assert scope["extensions"] is extensions
    assert extensions == {"http.response.zerocopysend": {}, "tls": tls}
    assert extensions["http.response.zerocopysend"] is zerocopy
    assert scope["mutated_after_end"] is True
    assert scope["path_params"] == {"name": "outer"}
    assert scope["remove_before_start"] == "restored"
    assert "remove_after_end" not in scope
    assert "outer_deleted" not in scope

    headers = dict(messages[0]["headers"])
    assert headers[b"accept-ranges"] == b"bytes"
    assert headers[b"etag"] == file_response.headers["etag"].encode("ascii")
    if kind == "multi_range":
        content_type, boundary = headers[b"content-type"].split(b"; boundary=")
        assert content_type == b"multipart/byteranges"
        assert b"content-range" not in headers
        expected = b""
        for start, end in [(0, 2), (65534, 65538)]:
            expected += (
                b"--"
                + boundary
                + b"\nContent-Type: text/plain\n"
                + f"Content-Range: bytes {start}-{end}/{len(data)}\n\n".encode("ascii")
                + data[start : end + 1]
                + b"\n"
            )
        expected += b"--" + boundary + b"--\n"
    elif kind == "single_range":
        assert headers[b"content-type"] == b"text/plain"
        assert headers[b"content-range"] == f"bytes 3-10/{len(data)}".encode("ascii")
        expected = data[3:11]
    else:
        assert headers[b"content-type"] == b"text/plain"
        assert b"content-range" not in headers
        expected = b"" if kind == "head" else data
    assert messages[0]["status"] == (206 if kind in ranges else 200)
    assert int(headers[b"content-length"]) == (
        len(data) if kind == "head" else len(expected)
    )
    assert all(message["type"] == "http.response.body" for message in messages[1:])
    assert b"".join(message["body"] for message in messages[1:]) == expected
    assert all(message["more_body"] for message in messages[1:-1])
    assert messages[-1] == {
        "type": "http.response.body",
        "body": b"",
        "more_body": False,
    }
    if kind == "full":
        assert len(messages[1:-1]) > 1
        assert all(len(message["body"]) <= 65536 for message in messages[1:-1])
    assert len(opened) == (0 if kind == "head" else 1)
    assert closed == opened


@pytest.mark.asyncio
@pytest.mark.parametrize("layers", [1, 3])
@pytest.mark.parametrize("kind", ["full", "single_range", "head"])
async def test_asgi_middleware_starlette_file_response_falls_back_to_body(
    asgi_exchange, tmp_path, layers, kind
):
    scope, _, send, messages = asgi_exchange
    tls = {"client": "ok"}
    response_extensions = {
        f"http.response.{name}": {}
        for name in ("pathsend", "early_hint", "push", "trailers", "debug")
    }
    extensions = {**response_extensions, "tls": tls}
    scope.update(
        asgi={"version": "3.0"},
        method="HEAD" if kind == "head" else "GET",
        headers=[(b"range", b"bytes=3-10")] if kind == "single_range" else [],
        extensions=extensions,
    )
    data = bytes(range(251)) * 600
    path = tmp_path / "starlette.txt"
    path.write_bytes(data)
    file_response = StarletteFileResponse(path, media_type="text/plain")
    incoming = iter([{"type": "http.request", "body": b"", "more_body": False}])

    async def receive():
        message = next(incoming, None)
        if message is not None:
            return message
        await asyncio.Future()

    async def app(inner_scope, receive, send):
        assert inner_scope is not scope
        assert inner_scope["extensions"] == {"tls": tls}
        assert inner_scope["extensions"]["tls"] is tls
        await file_response(inner_scope, receive, send)

    for _ in range(layers):
        app = asgi_passthrough(app)
    await asyncio.wait_for(app(scope, receive, send), timeout=3)
    assert scope["extensions"] is extensions
    assert extensions == {**response_extensions, "tls": tls}
    assert all(extensions[key] is value for key, value in response_extensions.items())
    headers = dict(messages[0]["headers"])
    if kind == "single_range":
        assert messages[0]["status"] == 206
        assert headers[b"content-range"] == f"bytes 3-10/{len(data)}".encode("ascii")
        assert headers[b"content-length"] == b"8"
        expected = data[3:11]
    else:
        assert messages[0]["status"] == 200
        assert b"content-range" not in headers
        assert int(headers[b"content-length"]) == len(data)
        expected = b"" if kind == "head" else data
    assert all(message["type"] == "http.response.body" for message in messages[1:])
    assert b"".join(message["body"] for message in messages[1:]) == expected
    assert messages[-1]["more_body"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("response_type", "extension"),
    [
        (FileResponse, "http.response.zerocopysend"),
        (StarletteFileResponse, "http.response.pathsend"),
    ],
)
async def test_asgi_middleware_replacement_file_keeps_outer_extensions(
    asgi_exchange, tmp_path, response_type, extension
):
    scope, receive, send, messages = asgi_exchange
    extensions = {extension: {}}
    scope.update(method="GET", headers=[], extensions=extensions)
    path = tmp_path / "replacement.txt"
    path.write_bytes(b"replacement")

    async def app(inner_scope, receive, send):
        assert inner_scope["extensions"] == {}
        await PlainTextResponse("discarded")(inner_scope, receive, send)

    @middleware
    async def replace(request, next_call):
        await next_call(request)
        assert request["extensions"] is extensions
        return response_type(str(path))

    await asyncio.wait_for(replace(app)(scope, receive, send), timeout=3)
    assert scope["extensions"] is extensions
    assert extensions == {extension: {}}
    assert [message["type"] for message in messages] == [
        "http.response.start",
        extension,
    ]
    assert dict(messages[0]["headers"])[b"content-length"] == b"11"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind",
    ["http.response.zerocopysend", "http.response.pathsend", "http.response.trailers"],
)
@pytest.mark.parametrize("phase", ["before_start", "after_start", "after_end"])
async def test_asgi_middleware_rejects_invalid_response_extensions(
    asgi_exchange, kind, phase
):
    scope, receive, send, messages = asgi_exchange
    scope["extensions"] = {kind: {}}

    async def app(inner_scope, receive, send):
        assert kind not in inner_scope["extensions"]
        if phase != "before_start":
            await send_http_start(send, 200, [])
        if phase == "after_end":
            await send_http_body(send, b"complete")
        await send({"type": kind})

    with pytest.raises(RuntimeError) as raised:
        await asyncio.wait_for(asgi_passthrough(app)(scope, receive, send), timeout=3)
    assert str(raised.value) == f"Unsupported ASGI response message type: {kind!r}."
    if phase == "before_start":
        assert messages == []
    elif phase == "after_start":
        assert [message["type"] for message in messages] == ["http.response.start"]
    else:
        assert [message["body"] for message in messages[1:]] == [b"complete", b""]


@pytest.mark.asyncio
@pytest.mark.parametrize("wrap_original", [False, True])
@pytest.mark.parametrize("consume", ["all", "early_close", "discard"])
async def test_asgi_middleware_closes_replaced_iterables(
    asgi_exchange, monkeypatch, wrap_original, consume
):
    scope, receive, capture, messages = asgi_exchange
    final_sent = asyncio.Event()
    drains_original = wrap_original and consume == "all"
    closed = []
    children = []
    responses = []
    generator_exits = []

    async def send(message):
        await capture(message)
        if message.get("more_body") is False:
            final_sent.set()

    async def app(scope, receive, send):
        children.append(asyncio.current_task())
        try:
            await send_http_start(send, 200, [])
            await send_http_body(send, b"one", more_body=True)
            if drains_original:
                await send_http_body(send, b"two")
                await final_sent.wait()
            else:
                await asyncio.Future()
        finally:
            closed.append("app")

    @middleware
    async def replace(request, next_call):
        response = await next_call(request)
        responses.append(response)
        source = response.iterable
        close_pipe = source.close

        def track_close():
            closed.append("pipe")
            close_pipe()

        monkeypatch.setattr(source, "close", track_close)

        async def generate():
            try:
                if wrap_original:
                    async for chunk in source:
                        yield chunk.upper()
                else:
                    yield b"ONE"
                    yield b"TWO"
            finally:
                generator_exits.append(True)

        generator = generate()

        class Replacement:
            def __aiter__(self):
                return generator

            async def aclose(self):
                closed.append("replacement")
                await generator.aclose()

        response.iterable = Replacement()
        if consume == "all":
            return response
        if consume == "early_close":
            stream = response.render_stream()
            try:
                assert await stream.__anext__() == b"ONE"
            finally:
                await stream.aclose()
        return PlainTextResponse("discarded")

    await asyncio.wait_for(replace(app)(scope, receive, send), timeout=3)
    assert len(children) == 1
    assert children[0].done()
    assert children[0].cancelled() is not drains_original
    assert responses[0]._pipe._drained is drains_original
    assert responses[0]._pipe._closed is not drains_original
    assert closed == (
        ["replacement", "app"] if drains_original else ["pipe", "app", "replacement"]
    )
    for _ in range(2):
        await responses[0].aclose()
    assert responses[0]._pipe._closed
    assert closed == (
        ["replacement", "app", "pipe"]
        if drains_original
        else ["pipe", "app", "replacement"]
    )
    assert generator_exits == ([] if consume == "discard" else [True])
    assert b"".join(message["body"] for message in messages[1:]) == (
        b"ONETWO" if consume == "all" else b"discarded"
    )
    assert messages[-1]["more_body"] is False


@pytest.mark.asyncio
async def test_asgi_middleware_abort_unblocks_app_sending_in_finally(asgi_exchange):
    scope, receive, send, messages = asgi_exchange
    finally_sent = False
    children = []

    async def app(scope, receive, send):
        nonlocal finally_sent
        children.append(asyncio.current_task())
        await send_http_start(send, 200, [])
        try:
            await send_http_body(send, b"one", more_body=True)
            await send_http_body(send, b"two", more_body=True)
        finally:
            await send_http_body(send, b"bye")
            finally_sent = True

    @middleware
    async def discard(request, next_call):
        await next_call(request)
        return PlainTextResponse("replacement")

    await asyncio.wait_for(discard(app)(scope, receive, send), timeout=3)
    assert finally_sent
    assert len(children) == 1
    assert children[0].cancelled()
    assert [message["body"] for message in messages[1:]] == [b"replacement"]


@pytest.mark.asyncio
async def test_asgi_next_response_closes_non_iterator_async_iterable_on_early_abort(
    asgi_exchange,
):
    scope, receive, send, _ = asgi_exchange
    closed = []
    children = []

    async def app(scope, receive, send):
        children.append(asyncio.current_task())
        try:
            await send_http_start(send, 200, [])
            await send_http_body(send, b"one", more_body=True)
            await asyncio.Future()
        finally:
            closed.append("app")

    class IterableWithoutAclose:
        def __init__(self, source):
            self.source = source

        def __aiter__(self):
            async def generate():
                try:
                    async for chunk in self.source:
                        yield chunk.upper()
                finally:
                    closed.append("iterator")

            return generate()

    response = await NextResponse.from_app(app, NextRequest(scope, receive, send))
    response.iterable = IterableWithoutAclose(response.iterable)
    stream = response.render_stream()
    try:
        assert await stream.__anext__() == b"ONE"
    finally:
        await stream.aclose()
    assert closed == ["app", "iterator"]
    assert len(children) == 1
    assert children[0].cancelled()


@pytest.mark.asyncio
async def test_asgi_next_response_wait_propagates_post_response_error(asgi_exchange):
    scope, receive, send, _ = asgi_exchange
    finish = asyncio.Event()
    error = ValueError("post-response work failed")
    children = []

    async def app(scope, receive, send):
        children.append(asyncio.current_task())
        await send_http_start(send, 200, [])
        await send_http_body(send, b"data")
        await finish.wait()
        raise error

    response = await NextResponse.from_app(app, NextRequest(scope, receive, send))
    try:
        assert [chunk async for chunk in response.render_stream()] == [b"data"]
        assert len(children) == 1
        assert not children[0].done()
        finish.set()
        with pytest.raises(ValueError) as raised:
            await asyncio.wait_for(response.wait(), timeout=3)
        assert raised.value is error
        assert children[0].done()
        await response.wait()
    finally:
        await response.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize("concurrent_call", ["close", "wait", "cancel_wait"])
async def test_asgi_next_response_concurrent_cleanup(asgi_exchange, concurrent_call):
    scope, receive, send, _ = asgi_exchange
    cleaning = asyncio.Event()
    finish = asyncio.Event()
    cleaned = asyncio.Event()

    async def app(scope, receive, send):
        await send_http_start(send, 200, [])
        try:
            await finish.wait()
        finally:
            cleaning.set()
            await finish.wait()
            cleaned.set()

    response = await NextResponse.from_app(app, NextRequest(scope, receive, send))
    producer = response._task
    callers = []
    try:
        if concurrent_call != "close":
            callers.append(asyncio.create_task(response.wait()))
            await asyncio.sleep(0)
        callers.append(asyncio.create_task(response.aclose()))
        await asyncio.wait_for(cleaning.wait(), timeout=3)
        if concurrent_call == "close":
            callers.append(asyncio.create_task(response.aclose()))
            await asyncio.sleep(0)
        elif concurrent_call == "cancel_wait":
            callers[0].cancel()
            await asyncio.sleep(0)
        assert all(not caller.done() for caller in callers)
        assert response._task is producer
        assert response._pipe._closed
        finish.set()
        results = await asyncio.wait_for(
            asyncio.gather(*callers, return_exceptions=True), timeout=3
        )
        assert results[1] is None
        if concurrent_call != "close":
            assert isinstance(results[0], asyncio.CancelledError)
        else:
            assert results[0] is None
        assert cleaned.is_set()
        assert producer.cancelled()
        assert response._task is None
        await response.wait()
    finally:
        finish.set()
        await response.aclose()
        await asyncio.gather(*callers, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("post_response_error", [False, True])
@pytest.mark.parametrize("discarded_starts_first", [False, True])
async def test_asgi_middleware_aborts_discarded_producer_before_wait(
    asgi_exchange, post_response_error, discarded_starts_first
):
    scope, receive, send, messages = asgi_exchange
    first_started = asyncio.Event()
    discarded_closed = asyncio.Event()
    producers = []
    starts = []
    error = ValueError("post-response work failed")

    async def app(scope, receive, send):
        index = len(producers)
        producers.append(asyncio.current_task())
        if index == 0:
            if discarded_starts_first:
                await first_started.wait()
            await send_http_start(send, 200, [])
            starts.append(index)
            first_started.set()
            await send_http_body(send, b"drained")
            await discarded_closed.wait()
            if post_response_error:
                raise error
        else:
            try:
                if not discarded_starts_first:
                    await first_started.wait()
                await send_http_start(send, 200, [])
                starts.append(index)
                first_started.set()
                await asyncio.Future()
            finally:
                discarded_closed.set()

    @middleware
    async def replace(request, next_call):
        drained, _ = await asyncio.gather(next_call(request), next_call(request))
        assert [chunk async for chunk in drained.render_stream()] == [b"drained"]
        return PlainTextResponse("replacement")

    invocation = asyncio.wait_for(replace(app)(scope, receive, send), timeout=3)
    if post_response_error:
        with pytest.raises(ValueError) as raised:
            await invocation
        assert raised.value is error
    else:
        await invocation
    assert starts == ([1, 0] if discarded_starts_first else [0, 1])
    assert producers[0].done()
    assert not producers[0].cancelled()
    assert producers[1].cancelled()
    assert discarded_closed.is_set()
    assert [message["body"] for message in messages[1:]] == [b"replacement"]


@pytest.mark.asyncio
async def test_asgi_middleware_cancels_all_discarded_producers_upfront(asgi_exchange):
    scope, receive, send, messages = asgi_exchange
    second_closed = asyncio.Event()
    producers = []
    closed = []

    async def app(scope, receive, send):
        index = len(producers)
        producers.append(asyncio.current_task())
        try:
            await send_http_start(send, 200, [])
            await asyncio.Future()
        finally:
            if index == 0:
                await second_closed.wait()
                closed.append("first")
            else:
                second_closed.set()
                closed.append("second")

    @middleware
    async def replace(request, next_call):
        await asyncio.gather(next_call(request), next_call(request))
        return PlainTextResponse("replacement")

    try:
        await asyncio.wait_for(replace(app)(scope, receive, send), timeout=3)
    finally:
        second_closed.set()
        for producer in producers:
            if not producer.done():
                producer.cancel()
        await asyncio.gather(*producers, return_exceptions=True)

    assert len(producers) == 2
    assert all(producer.cancelled() for producer in producers)
    assert closed == ["second", "first"]
    assert [message["body"] for message in messages[1:]] == [b"replacement"]


@pytest.mark.asyncio
@pytest.mark.parametrize("fail", [False, True])
async def test_asgi_middleware_concurrent_next_calls(asgi_exchange, fail):
    scope, receive, send, messages = asgi_exchange
    second_entered = asyncio.Event()
    late_start = asyncio.Event()
    error = ValueError("failed before sending response start")
    producers = []
    calls = []
    closed = []

    async def app(scope, receive, send):
        index = len(producers)
        producers.append(asyncio.current_task())
        try:
            if index == 0:
                await second_entered.wait()
                if fail:
                    raise error
            else:
                second_entered.set()
                if fail:
                    await late_start.wait()
            await send_http_start(send, 200, [])
            await send_http_body(send, str(index).encode())
        finally:
            closed.append(index)

    @middleware
    async def concurrent(request, next_call):
        async def call_next():
            calls.append(asyncio.current_task())
            return await next_call(request)

        first, second = await asyncio.gather(call_next(), call_next())
        assert [chunk async for chunk in second.render_stream()] == [b"1"]
        return first

    try:
        result = concurrent(app)(scope, receive, send)
        if fail:
            with pytest.raises(ValueError) as raised:
                await asyncio.wait_for(result, timeout=3)
            assert raised.value is error
            assert producers[1].cancelled()
            assert messages == []
        else:
            await asyncio.wait_for(result, timeout=3)
            assert [message["body"] for message in messages[1:]] == [b"0", b""]
        assert len(producers) == 2
        assert all(producer.done() for producer in producers)
        assert sorted(closed) == [0, 1]
        results = await asyncio.wait_for(
            asyncio.gather(*calls, return_exceptions=True), timeout=3
        )
        if fail:
            assert results[0] is error
            assert isinstance(results[1], asyncio.CancelledError)
    finally:
        for task in [*calls, *producers]:
            if not task.done():
                task.cancel()
        await asyncio.gather(*calls, *producers, return_exceptions=True)


@pytest.mark.asyncio
async def test_asgi_middleware_rejects_next_call_after_cleanup(asgi_exchange):
    scope, receive, send, _ = asgi_exchange

    async def app(scope, receive, send):
        pytest.fail("A late next_call started the downstream application")

    @middleware
    async def defer(request, next_call):
        nonlocal late_call
        late_call = partial(next_call, request)
        return PlainTextResponse("done")

    late_call = None
    await defer(app)(scope, receive, send)
    with pytest.raises(
        RuntimeError, match="Cannot call next_call after middleware cleanup started"
    ):
        await asyncio.wait_for(late_call(), timeout=3)


@pytest.mark.asyncio
async def test_asgi_next_response_does_not_close_borrowed_pipe(asgi_exchange):
    scope, receive, send, _ = asgi_exchange
    effects = []
    cleaned = asyncio.Event()

    async def app(scope, receive, send):
        try:
            await send_http_start(send, 200, [])
            await send_http_body(send, b"buffered", more_body=True)
            await send_http_body(send, b"blocked")
            effects.append("unexpected side effect")
        finally:
            cleaned.set()

    owner = await NextResponse.from_app(app, NextRequest(scope, receive, send))
    producer = owner._task
    try:
        await NextResponse(owner.iterable).aclose()
        for _ in range(3):
            await asyncio.sleep(0)
        assert not owner._pipe._closed
        assert not producer.done()
        assert effects == []
    finally:
        await asyncio.wait_for(owner.aclose(), timeout=3)
    assert owner._pipe._closed
    assert producer.cancelled()
    assert cleaned.is_set()
    assert effects == []


@pytest.mark.asyncio
@pytest.mark.parametrize("wrap", ["shared", "transformed", "nested", "manual"])
async def test_asgi_next_response_duplex_post_preserves_receive(asgi_exchange, wrap):
    _, _, capture, messages = asgi_exchange
    scope = {"type": "http", "method": "POST"}
    started = asyncio.Event()
    incoming = iter(
        [
            {"type": "http.request", "body": b"first ", "more_body": True},
            {"type": "http.request", "body": b"second", "more_body": False},
        ]
    )
    downstream = None
    received = []

    async def receive():
        assert asyncio.current_task() is downstream
        assert started.is_set()
        return next(incoming)

    async def send(message):
        await capture(message)
        if message["type"] == "http.response.start":
            started.set()

    async def app(scope, receive, send):
        nonlocal downstream
        downstream = asyncio.current_task()
        await send_http_start(send, 202, [])
        await started.wait()
        while True:
            message = await receive()
            received.append(message["body"])
            if not message["more_body"]:
                break
        await send_http_body(send, b"".join(received))

    async def transform(source):
        async for chunk in source:
            yield chunk.upper()

    def rewrap(response):
        source = response.iterable if wrap == "shared" else transform(response.iterable)
        return NextResponse(source, response.status_code, response.headers)

    @middleware
    async def rewrap_middleware(request, next_call):
        return rewrap(await next_call(request))

    async def manual(scope, receive, send):
        response = await NextResponse.from_app(app, NextRequest(scope, receive, send))
        try:
            await rewrap(response)(scope, receive, send)
            await response.wait()
        finally:
            await response.aclose()

    wrapped = rewrap_middleware(app)
    if wrap == "nested":
        wrapped = asgi_passthrough(wrapped)
    elif wrap == "manual":
        wrapped = manual
    await asyncio.wait_for(wrapped(scope, receive, send), timeout=3)
    assert received == [b"first ", b"second"]
    assert messages[0]["status"] == 202
    expected = b"first second" if wrap == "shared" else b"FIRST SECOND"
    assert [message["body"] for message in messages[1:]] == [expected, b""]


@pytest.mark.asyncio
async def test_asgi_next_response_propagates_replacement_close_error(
    asgi_exchange, monkeypatch
):
    scope, receive, send, messages = asgi_exchange
    closed = []
    error = ValueError("replacement close failed")

    async def app(scope, receive, send):
        await send_http_start(send, 200, [])
        try:
            await send_http_body(send, b"unused", more_body=True)
            await asyncio.Future()
        finally:
            closed.append("app")

    class Replacement:
        async def __aiter__(self):
            yield b"replacement"

        async def aclose(self):
            closed.append("replacement")
            raise error

    response = await NextResponse.from_app(app, NextRequest(scope, receive, send))
    producer = response._task
    close_pipe = response._pipe.close

    def track_close():
        closed.append("pipe")
        close_pipe()

    monkeypatch.setattr(response._pipe, "close", track_close)
    response.iterable = Replacement()
    try:
        with pytest.raises(ValueError) as raised:
            await asyncio.wait_for(response(scope, receive, send), timeout=3)
        assert raised.value is error
    finally:
        await response.aclose()
    assert closed == ["pipe", "app", "replacement"]
    assert producer.cancelled()
    assert response._pipe._closed
    assert [message["body"] for message in messages[1:]] == [b"replacement"]


@pytest.mark.asyncio
@pytest.mark.parametrize("close_before_iteration", [True, False])
async def test_asgi_next_response_cannot_render_twice(close_before_iteration):
    iterations = []
    closed = []

    class ReusableBody:
        async def __aiter__(self):
            iterations.append(True)
            try:
                yield b"first"
                yield b"second"
            finally:
                closed.append(True)

    response = NextResponse(ReusableBody())
    if close_before_iteration:
        await response.aclose()
    else:
        stream = response.render_stream()
        try:
            assert await stream.__anext__() == b"first"
            assert [chunk async for chunk in response.render_stream()] == []
            assert [chunk async for chunk in stream] == [b"second"]
        finally:
            await stream.aclose()
    assert [chunk async for chunk in response.render_stream()] == []
    assert iterations == closed == ([] if close_before_iteration else [True])


@pytest.mark.asyncio
@pytest.mark.parametrize("cancel_waiter", [False, True])
async def test_asgi_next_response_joins_iterable_cleanup(cancel_waiter):
    started = asyncio.Event()
    release = asyncio.Event()
    finished = asyncio.Event()
    closes = []

    class Body:
        async def __aiter__(self):
            yield b"unused"

        async def aclose(self):
            closes.append(True)
            started.set()
            await response.aclose()
            await release.wait()
            finished.set()

    response = NextResponse(Body())
    owner = asyncio.create_task(response.aclose())
    waiter = None
    try:
        await asyncio.wait_for(started.wait(), timeout=3)
        waiter = asyncio.create_task(response.aclose())
        await asyncio.sleep(0)
        assert not waiter.done()
        if cancel_waiter:
            waiter.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(waiter, timeout=3)
            assert not owner.done()
            assert not finished.is_set()
        release.set()
        await asyncio.wait_for(owner, timeout=3)
        if not cancel_waiter:
            await asyncio.wait_for(waiter, timeout=3)
        assert finished.is_set()
        assert closes == [True]
    finally:
        release.set()
        callers = [owner] if waiter is None else [owner, waiter]
        for caller in callers:
            if not caller.done():
                caller.cancel()
        await asyncio.gather(*callers, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("error_type", [KeyboardInterrupt, SystemExit])
async def test_asgi_next_response_closes_original_after_replacement_close_error(
    error_type,
):
    closed = []
    error = error_type("replacement cleanup failed")

    class Body:
        def __init__(self, name):
            self.name = name

        async def __aiter__(self):
            yield b"unused"

        async def aclose(self):
            closed.append(self.name)
            if self.name == "replacement":
                raise error

    response = NextResponse(Body("original"))
    response.iterable = Body("replacement")
    with pytest.raises(error_type) as raised:
        await response.aclose()
    assert raised.value is error
    await response.aclose()
    assert closed == ["replacement", "original"]


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["start", "body", "end"])
async def test_asgi_middleware_send_failure_closes_inner_app(asgi_exchange, phase):
    scope, receive, _, _ = asgi_exchange
    error = RuntimeError("outer send failed")
    children = []
    closed = []

    async def app(scope, receive, send):
        children.append(asyncio.current_task())
        try:
            await send_http_start(send, 200, [])
            await send_http_body(send, b"one", more_body=True)
            await send_http_body(send, b"two")
            await asyncio.Future()
        finally:
            await asyncio.sleep(0)
            closed.append(True)

    async def send(message):
        if (
            (phase == "start" and message["type"] == "http.response.start")
            or (phase == "body" and message.get("body") == b"two")
            or (phase == "end" and message.get("more_body") is False)
        ):
            raise error

    with pytest.raises(RuntimeError) as raised:
        await asyncio.wait_for(asgi_passthrough(app)(scope, receive, send), timeout=3)
    assert raised.value is error
    assert len(children) == 1
    assert children[0].cancelled()
    assert closed == [True]


@pytest.mark.asyncio
async def test_stacked_asgi_middleware_applies_streaming_backpressure(asgi_exchange):
    scope, receive, capture, messages = asgi_exchange
    chunks = [str(index).encode("ascii") for index in range(24)]
    produced = []
    first_sent = asyncio.Event()
    produce_more = asyncio.Event()
    release_send = asyncio.Event()

    async def app(scope, receive, send):
        await send_http_start(send, 200, [])
        for chunk in chunks:
            produced.append(chunk)
            await send_http_body(send, chunk, more_body=True)
            if chunk == chunks[0]:
                await produce_more.wait()
        await send_http_body(send)

    async def send(message):
        await capture(message)
        if message.get("body") == chunks[0]:
            first_sent.set()
            await release_send.wait()

    wrapped = asgi_passthrough(asgi_passthrough(asgi_passthrough(app)))
    task = asyncio.create_task(wrapped(scope, receive, send))
    try:
        await asyncio.wait_for(first_sent.wait(), timeout=3)
        assert produced == chunks[:1]
        assert messages[1]["body"] == chunks[0]
        produce_more.set()
        # Let the runnable producers fill the pipes while outer send is blocked.
        for _ in chunks:
            await asyncio.sleep(0)
        # Three queued chunks, two forwarding chunks and one blocked app push.
        assert 1 < len(produced) <= 1 + 3 + 2 + 1
        assert len(messages) == 2
        assert not task.done()
        release_send.set()
        await asyncio.wait_for(task, timeout=3)
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
    assert produced == chunks
    assert [message["body"] for message in messages[1:]] == [*chunks, b""]
    assert all(message["more_body"] for message in messages[1:-1])
    assert messages[-1]["more_body"] is False


@pytest.mark.asyncio
async def test_asgi_multiple_set_cookie_and_http2_cookie():
    c1 = "a=1; Expires=Wed, 21 Oct 2015 07:28:00 GMT; Path=/"
    c2 = "b=2; Expires=Thu, 22 Oct 2015 07:28:00 GMT; HttpOnly"

    async def collect(app, headers=None):
        sent = []
        called = False

        async def receive():
            nonlocal called
            if not called:
                called = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await asyncio.Future()

        async def send(message):
            sent.append(message)

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/",
            "headers": headers or [],
        }
        await app(scope, receive, send)
        return sent

    @request_response
    async def view(request: Request) -> Response:
        resp = PlainTextResponse(json.dumps(request.cookies, sort_keys=True))
        resp.headers.append("Set-Cookie", c1)
        resp.headers.append("Set-Cookie", c2)
        resp.set_cookie("c", "3", path="/")
        return resp

    @middleware
    async def add_cookie(request, next_call):
        resp = await next_call(request)
        resp.headers.append("Set-Cookie", "mw=1; Path=/")
        resp.set_cookie("mw2", "2", path="/")
        return resp

    @middleware
    async def passthrough(request, next_call):
        return await next_call(request)

    # Plain response + HTTP/2 split Cookie frames.
    sent = await collect(view, headers=[(b"cookie", b"x=1"), (b"cookie", b"y=2")])
    set_cookies = [v for k, v in sent[0]["headers"] if k == b"set-cookie"]
    assert set_cookies == [c1.encode(), c2.encode(), b"c=3; path=/; samesite=lax"]
    assert b"".join(m["body"] for m in sent[1:]) == b'{"x": "1", "y": "2"}'

    # Nested middleware preserves every Set-Cookie separately.
    sent = await collect(passthrough(add_cookie(view)))
    set_cookies = [v for k, v in sent[0]["headers"] if k == b"set-cookie"]
    assert set_cookies == [
        c1.encode(),
        c2.encode(),
        b"c=3; path=/; samesite=lax",
        b"mw=1; Path=/",
        b"mw2=2; path=/; samesite=lax",
    ]

    # Middleware can still replace or delete Set-Cookie via Mapping API.
    @middleware
    async def replace_cookie(request, next_call):
        resp = await next_call(request)
        resp.headers["Set-Cookie"] = "only=1"
        return resp

    sent = await collect(replace_cookie(view))
    assert [v for k, v in sent[0]["headers"] if k == b"set-cookie"] == [b"only=1"]

    # SendEventResponse preserves multi-value Headers passed to __init__.
    async def sse_gen():
        yield ServerSentEvent(data="ok")

    sse = SendEventResponse(
        sse_gen(), headers=Headers([("Set-Cookie", c1), ("Set-Cookie", c2)])
    )
    sent = await collect(sse)
    assert [v for k, v in sent[0]["headers"] if k == b"set-cookie"] == [
        c1.encode(),
        c2.encode(),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("mode", ["plain", "middleware_stream", "nested_transform"])
async def test_asgi_stream_response_duplex_and_empty_frame_preservation(mode):
    frames = [
        {"type": "http.request", "body": b"one-", "more_body": True},
        {"type": "http.request", "body": b"", "more_body": True},
        {"type": "http.request", "body": b"two", "more_body": False},
    ]
    incoming = iter(frames)
    in_receive = False
    raw_calls = 0
    observed_frames = []
    sent = []

    async def receive():
        nonlocal in_receive, raw_calls
        assert not in_receive, "Concurrent raw receive() calls"
        in_receive = True
        raw_calls += 1
        try:
            await asyncio.sleep(0)
            msg = next(incoming, None)
            if msg is None:
                await asyncio.Future()
            return msg
        finally:
            in_receive = False

    async def send(message):
        sent.append(message)

    @request_response
    async def duplex_view(request: Request) -> Response:
        async def gen():
            # Let disconnect watcher run first to exercise 1-slot handoff & backpressure.
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            # Bounded 1-message buffer: raw receive() must not read past frame 1 yet.
            assert raw_calls <= 1
            while True:
                msg = await request._receive()
                observed_frames.append((msg["body"], msg.get("more_body")))
                if msg["body"]:
                    yield msg["body"]
                if not msg.get("more_body", False):
                    break

        return StreamResponse(gen())

    @middleware
    async def wrap_stream(request, next_call):
        resp = await next_call(request)
        return StreamResponse(resp.iterable, resp.status_code, resp.headers)

    async def upper(iterable):
        async for chunk in iterable:
            yield chunk.upper()

    @middleware
    async def wrap_transform(request, next_call):
        resp = await next_call(request)
        return NextResponse(upper(resp.iterable), resp.status_code, resp.headers)

    app = duplex_view
    if mode == "middleware_stream":
        app = wrap_stream(app)
    elif mode == "nested_transform":
        app = asgi_passthrough(wrap_transform(app))

    scope = {"type": "http", "method": "POST", "path": "/", "headers": []}
    await asyncio.wait_for(app(scope, receive, send), timeout=3)

    # Exact event stream preserved, including empty more_body=True frame.
    assert observed_frames == [(b"one-", True), (b"", True), (b"two", False)]
    body = b"".join(m["body"] for m in sent if m["type"] == "http.response.body")
    assert body == (b"ONE-TWO" if mode == "nested_transform" else b"one-two")


@pytest.mark.asyncio
async def test_asgi_disconnect_asgi24_and_cooperative_streaming():
    scope = {"type": "http", "method": "GET", "path": "/", "headers": []}

    # 1. ASGI 2.4 send() error stops StreamResponse and @middleware(NextResponse)
    #    cleanly and runs generator / downstream finally cleanup.
    for wrapped in (False, True):
        cleaned_up = False
        first_sent = asyncio.Event()
        fail_send = False

        async def send(message):
            if fail_send:
                raise OSError("Client disconnected")
            if message["type"] == "http.response.body" and message.get("body"):
                first_sent.set()

        async def never_recv():
            await asyncio.Future()

        async def ticking_gen():
            nonlocal cleaned_up
            try:
                yield b"first"
                while True:
                    await asyncio.sleep(0.01)
                    yield b"tick"
            finally:
                cleaned_up = True

        @request_response
        async def app(request: Request) -> Response:
            return StreamResponse(ticking_gen())

        target = asgi_passthrough(app) if wrapped else app
        task = asyncio.create_task(target(scope, never_recv, send))
        await asyncio.wait_for(first_sent.wait(), timeout=3)
        fail_send = True
        with pytest.raises(OSError, match="Client disconnected"):
            await asyncio.wait_for(task, timeout=3)
        assert cleaned_up is True

    # 2. Cooperative StreamResponse stops between chunks on http.disconnect
    #    (both direct @request_response and wrapped in @middleware).
    for wrapped in (False, True):
        disconnect = asyncio.Event()
        first_sent = asyncio.Event()
        cleaned_up = False

        async def recv():
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def send_ok(message):
            if message["type"] == "http.response.body" and message.get("body"):
                first_sent.set()

        async def gen():
            nonlocal cleaned_up
            try:
                yield b"first"
                while True:
                    await asyncio.sleep(0.01)
                    yield b"tick"
            finally:
                cleaned_up = True

        @request_response
        async def stream_app(request: Request) -> Response:
            return StreamResponse(gen())

        target = asgi_passthrough(stream_app) if wrapped else stream_app
        task = asyncio.create_task(target(scope, recv, send_ok))
        await asyncio.wait_for(first_sent.wait(), timeout=3)
        disconnect.set()
        await asyncio.wait_for(task, timeout=3)
        assert cleaned_up is True

    # 3. Post-response disconnect after NextResponse body EOF does not abort wait().
    disconnect = asyncio.Event()
    body_finished = asyncio.Event()
    post_work_done = False

    async def post_recv():
        await disconnect.wait()
        return {"type": "http.disconnect"}

    async def post_send(message):
        if (
            message["type"] == "http.response.body"
            and message.get("more_body") is False
        ):
            body_finished.set()
            disconnect.set()

    async def post_app(scope, receive, send):
        nonlocal post_work_done
        await send_http_start(send, 200, [])
        await send_http_body(send, b"done")
        await body_finished.wait()
        await asyncio.sleep(0)
        post_work_done = True

    await asyncio.wait_for(
        asgi_passthrough(post_app)(scope, post_recv, post_send), timeout=3
    )
    assert post_work_done is True


@pytest.mark.asyncio
async def test_asgi_shared_receive_coordination_and_error():
    loop = asyncio.get_running_loop()
    loop_errors = []
    old_handler = loop.get_exception_handler()
    loop.set_exception_handler(lambda _loop, ctx: loop_errors.append(ctx))
    scope = {"type": "http", "method": "POST", "path": "/", "headers": []}

    try:
        # 1. Delayed POST body shared between StreamResponse watcher and body reader
        #    never invokes raw receive() concurrently and never drops body bytes.
        release_body = asyncio.Event()
        watcher_started = asyncio.Event()
        in_receive = False
        raw_calls = 0

        async def receive():
            nonlocal in_receive, raw_calls
            assert not in_receive, "Concurrent raw receive() calls"
            in_receive = True
            raw_calls += 1
            try:
                if raw_calls == 1:
                    watcher_started.set()
                    await release_body.wait()
                    return {
                        "type": "http.request",
                        "body": b"delayed",
                        "more_body": False,
                    }
                await asyncio.Future()
            finally:
                in_receive = False

        @request_response
        async def duplex_view(request: Request) -> Response:
            async def gen():
                await watcher_started.wait()
                await asyncio.sleep(0)
                loop.call_soon(release_body.set)
                yield await request.body

            return StreamResponse(gen())

        sent = []
        await asyncio.wait_for(
            asgi_passthrough(duplex_view)(
                scope, receive, lambda m: asyncio.sleep(0, result=sent.append(m))
            ),
            timeout=3,
        )
        assert b"".join(m["body"] for m in sent[1:]) == b"delayed"

        # 2. Raw receive() error propagates to body reader cleanly without deadlock
        #    or unretrieved task exception warnings on StreamResponse.
        async def failing_receive():
            await asyncio.sleep(0)
            raise RuntimeError("transport receive failed")

        shared = share_receive(failing_receive)
        req = Request(scope, shared)
        with pytest.raises(RuntimeError, match="transport receive failed"):
            await req.body

        async def finite_gen():
            yield b"ok"
            await asyncio.sleep(0.01)

        await asyncio.wait_for(
            StreamResponse(finite_gen())(
                scope, share_receive(failing_receive), lambda _m: asyncio.sleep(0)
            ),
            timeout=3,
        )
        await asyncio.sleep(0)
        assert loop_errors == []
    finally:
        loop.set_exception_handler(old_handler)


@pytest.mark.asyncio
async def test_asgi_starlette_middleware_interop():
    from starlette.middleware.gzip import GZipMiddleware

    c1 = "a=1; Expires=Wed, 21 Oct 2015 07:28:00 GMT; Path=/"
    c2 = "b=2; Path=/; HttpOnly"

    @request_response
    async def view(request: Request) -> Response:
        async def gen():
            for _ in range(20):
                yield b"hello-starlette-interop-"

        resp = StreamResponse(gen(), content_type="text/plain")
        resp.headers.append("Set-Cookie", c1)
        resp.headers.append("Set-Cookie", c2)
        return resp

    @middleware
    async def add_header(request, next_call):
        resp = await next_call(request)
        resp.headers.append("Set-Cookie", "mw=1; Path=/")
        resp.headers["X-Baize"] = "ok"
        return resp

    for app in (
        GZipMiddleware(add_header(asgi_passthrough(view)), minimum_size=10),
        add_header(GZipMiddleware(asgi_passthrough(view), minimum_size=10)),
    ):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            response = await client.get("/", headers={"Accept-Encoding": "gzip"})
            assert response.status_code == 200
            assert response.headers["x-baize"] == "ok"
            assert response.headers.get_list("set-cookie") == [c1, c2, "mw=1; Path=/"]
            assert response.text == "hello-starlette-interop-" * 20


@pytest.mark.asyncio
async def test_asgi_middleware_third_party_receive_wrapper_and_share_receive():
    in_raw_receive = False
    proxy_seen = []
    sent = []
    first_echoed = asyncio.Event()
    incoming = [
        {"type": "http.request", "body": b"alpha-", "more_body": True},
        {"type": "http.request", "body": b"beta", "more_body": False},
    ]
    idx = 0

    async def raw_receive():
        nonlocal in_raw_receive, idx
        assert not in_raw_receive, "Concurrent calls to raw receive()"
        in_raw_receive = True
        try:
            if idx == 1:
                await asyncio.wait_for(first_echoed.wait(), timeout=3)
            if idx < len(incoming):
                msg = incoming[idx]
                idx += 1
                return msg
            await asyncio.Future()
        finally:
            in_raw_receive = False

    async def raw_send(message):
        sent.append(message)
        if message["type"] == "http.response.body" and message.get("body") == b"ALPHA-":
            first_echoed.set()

    def third_party_receive_proxy(app):
        async def wrapped(scope, receive, send):
            async def proxy_receive():
                msg = await receive()
                proxy_seen.append((msg.get("body"), msg.get("more_body")))
                return msg

            await app(scope, proxy_receive, send)

        return wrapped

    async def direct_app(scope, receive, send):
        receive = share_receive(receive)
        request = Request(scope, receive, send)

        async def echo():
            async for chunk in request.stream():
                yield chunk.upper()

        await StreamResponse(echo(), content_type="text/plain")(scope, receive, send)

    @request_response
    async def view_app(request: Request) -> Response:
        async def echo():
            async for chunk in request.stream():
                yield chunk.upper()

        return StreamResponse(echo(), content_type="text/plain")

    for target in (direct_app, view_app):
        proxy_seen.clear()
        sent.clear()
        first_echoed.clear()
        idx = 0
        await asyncio.wait_for(
            asgi_passthrough(third_party_receive_proxy(target))(
                {"type": "http", "method": "POST", "path": "/", "headers": []},
                raw_receive,
                raw_send,
            ),
            timeout=3,
        )
        assert proxy_seen[:2] == [(b"alpha-", True), (b"beta", False)]
        assert (
            b"".join(m["body"] for m in sent if m["type"] == "http.response.body")
            == b"ALPHA-BETA"
        )


@pytest.mark.asyncio
async def test_asgi_httpx_empty_more_body_preamble_disconnect_and_bounded_upload():
    scope = {"type": "http", "method": "GET", "path": "/", "headers": []}

    # 1. httpx.ASGITransport GET sends empty more_body=True then empty more_body=False:
    #    disconnect is observed cooperatively when unread, and frames are preserved
    #    verbatim when read.
    for wrapped in (False, True):
        disconnect, first_sent, cleaned_up = asyncio.Event(), asyncio.Event(), False
        preamble = iter(
            [
                {"type": "http.request", "body": b"", "more_body": True},
                {"type": "http.request", "body": b"", "more_body": False},
            ]
        )

        async def receive():
            msg = next(preamble, None)
            if msg is not None:
                return msg
            await disconnect.wait()
            return {"type": "http.disconnect"}

        async def ticking_gen():
            nonlocal cleaned_up
            try:
                yield b"ok"
                while True:
                    await asyncio.sleep(0.01)
                    yield b"tick"
            finally:
                cleaned_up = True

        async def raw_app(sc, r, s):
            await StreamResponse(ticking_gen())(sc, r, s)

        task = asyncio.create_task(
            (asgi_passthrough(raw_app) if wrapped else raw_app)(
                scope,
                receive,
                lambda m: asyncio.sleep(
                    0, result=first_sent.set() if m.get("body") == b"ok" else None
                ),
            )
        )
        await asyncio.wait_for(first_sent.wait(), timeout=3)
        disconnect.set()
        await asyncio.wait_for(task, timeout=3)
        assert cleaned_up is True

    observed = []
    frames = iter(
        [
            {"type": "http.request", "body": b"", "more_body": True},
            {"type": "http.request", "body": b"", "more_body": False},
        ]
    )

    async def frame_receive():
        return next(frames, None) or await asyncio.Future()

    async def observer_app(sc, r, s):
        await send_http_start(s, 200, [])
        await asyncio.sleep(0)
        while True:
            msg = await r()
            observed.append((msg["type"], msg.get("body"), msg.get("more_body")))
            if not msg.get("more_body", False):
                break
        await send_http_body(s, b"ok")

    await asyncio.wait_for(
        asgi_passthrough(observer_app)(
            scope, frame_receive, lambda _m: asyncio.sleep(0)
        ),
        timeout=3,
    )
    assert observed == [("http.request", b"", True), ("http.request", b"", False)]

    # 2. Non-empty upload stays bounded to 1 chunk when app never reads request body.
    pulls = 0

    async def upload_receive():
        nonlocal pulls
        pulls += 1
        return {
            "type": "http.request",
            "body": f"c{pulls}".encode(),
            "more_body": pulls < 3,
        }

    async def non_reading_stream(sc, r, s):
        async def gen():
            yield b"a"
            await asyncio.sleep(0.02)
            yield b"b"

        await StreamResponse(gen())(sc, r, s)

    await asyncio.wait_for(
        asgi_passthrough(non_reading_stream)(
            {"type": "http", "method": "POST", "path": "/", "headers": []},
            upload_receive,
            lambda _m: asyncio.sleep(0),
        ),
        timeout=3,
    )
    assert pulls == 1


@pytest.mark.asyncio
async def test_asgi_streaming_same_task_contextvar_timeouts_and_anyio():
    import anyio

    ctx: ContextVar[str] = ContextVar("stream_ctx", default="unset")
    scope = {"type": "http", "method": "GET", "path": "/", "headers": []}

    async def never_recv():
        await asyncio.Future()

    async def noop_send(_m):
        pass

    # 1. StreamResponse runs in caller's task/context: ContextVar.reset(outer_token)
    #    and ContextVar.set() work identically to plain same-task iteration.
    caller_task = asyncio.current_task()
    gen_task = None
    outer_token = ctx.set("outer-value")
    try:

        async def same_ctx_gen():
            nonlocal gen_task
            gen_task = asyncio.current_task()
            assert ctx.get() == "outer-value"
            ctx.reset(outer_token)
            assert ctx.get() == "unset"
            ctx.set("written-by-stream")
            yield b"ok"

        sent = []
        await StreamResponse(same_ctx_gen())(
            scope, never_recv, lambda m: asyncio.sleep(0, result=sent.append(m))
        )
        assert gen_task is caller_task
        assert ctx.get() == "written-by-stream"
        assert (
            b"".join(m["body"] for m in sent if m["type"] == "http.response.body")
            == b"ok"
        )
    finally:
        ctx.set("unset")

    # 2. Middleware NextResponse iterates its stream in caller's task/context while
    #    downstream inherits ContextVar values set by middleware.
    mw_gen_task = None

    @middleware
    async def set_and_wrap_ctx(request, next_call):
        token = ctx.set("from-middleware")
        resp = await next_call(request)
        orig = resp.iterable

        async def wrap():
            nonlocal mw_gen_task
            mw_gen_task = asyncio.current_task()
            ctx.reset(token)
            ctx.set("written-by-middleware-stream")
            async for chunk in orig:
                yield chunk

        resp.iterable = wrap()
        return resp

    @request_response
    async def view(request: Request) -> Response:
        async def gen():
            yield ctx.get().encode()

        return StreamResponse(gen())

    sent = []
    await set_and_wrap_ctx(view)(
        scope, never_recv, lambda m: asyncio.sleep(0, result=sent.append(m))
    )
    assert mw_gen_task is caller_task
    assert ctx.get() == "written-by-middleware-stream"
    assert (
        b"".join(m["body"] for m in sent if m["type"] == "http.response.body")
        == b"from-middleware"
    )
    ctx.set("unset")

    # 3. Outer task cancellation runs generator aclose() once with zero leaked tasks.
    in_aclose, release_aclose, first_sent = (
        asyncio.Event(),
        asyncio.Event(),
        asyncio.Event(),
    )
    aclose_calls, aclose_completed = 0, False

    async def gen_cleanup():
        nonlocal aclose_calls, aclose_completed
        try:
            yield b"first"
            await asyncio.Future()
        finally:
            aclose_calls += 1
            in_aclose.set()
            await release_aclose.wait()
            aclose_completed = True

    before = set(asyncio.all_tasks())
    task = asyncio.create_task(
        StreamResponse(gen_cleanup())(
            scope,
            never_recv,
            lambda m: asyncio.sleep(
                0, result=first_sent.set() if m.get("body") == b"first" else None
            ),
        )
    )
    await asyncio.wait_for(first_sent.wait(), timeout=3)
    task.cancel()
    await asyncio.wait_for(in_aclose.wait(), timeout=3)
    release_aclose.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, timeout=3)
    assert aclose_calls == 1 and aclose_completed is True
    assert set(asyncio.all_tasks()) - before == set()

    # 4. Internal and outer anyio.move_on_after + asyncio.wait_for / asyncio.timeout
    #    work cleanly without special AnyIO internals.
    sent = []

    async def gen_anyio_timeout():
        with anyio.move_on_after(0.01):
            await anyio.sleep_forever()
        yield b"after-anyio"

    await asyncio.wait_for(
        StreamResponse(gen_anyio_timeout())(
            scope, never_recv, lambda m: asyncio.sleep(0, result=sent.append(m))
        ),
        timeout=3,
    )
    assert (
        b"".join(m["body"] for m in sent if m["type"] == "http.response.body")
        == b"after-anyio"
    )

    anyio_cleaned = False

    async def gen_forever():
        nonlocal anyio_cleaned
        try:
            yield b"first"
            await anyio.sleep_forever()
        finally:
            anyio_cleaned = True

    with anyio.move_on_after(0.02) as cancel_scope:
        await StreamResponse(gen_forever())(scope, never_recv, noop_send)
    assert cancel_scope.cancelled_caught is True
    assert anyio_cleaned is True

    if sys.version_info >= (3, 11):
        timeout_cleaned = False

        async def gen_timeout():
            nonlocal timeout_cleaned
            try:
                yield b"first"
                await asyncio.Future()
            finally:
                timeout_cleaned = True

        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.02):
                await StreamResponse(gen_timeout())(scope, never_recv, noop_send)
        assert timeout_cleaned is True


def test_asgi_request_and_share_receive_sync_construction():
    # Sync construction outside running loop must not require an active event loop (3.9).
    async def dummy_receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    asyncio.run(asyncio.sleep(0))
    req = Request({"type": "http", "method": "GET", "path": "/"}, dummy_receive)
    shared = share_receive(dummy_receive)
    assert share_receive(shared) is shared
    assert req == Request({"type": "http", "method": "GET", "path": "/"}, shared)


@pytest.mark.asyncio
async def test_asgi_real_tcp_h11_disconnect_duplex_and_cleanup():
    import h11

    async def start_h11_asgi_server(app, spec_version: str):
        app_done = asyncio.Event()
        app_errors: list = []

        async def handle_client(
            reader: asyncio.StreamReader, writer: asyncio.StreamWriter
        ):
            conn = h11.Connection(h11.SERVER)
            queue: asyncio.Queue = asyncio.Queue()
            disconnected = False

            request_event = None
            while request_event is None:
                data = await reader.read(4096)
                if not data:
                    writer.close()
                    return
                conn.receive_data(data)
                while True:
                    ev = conn.next_event()
                    if isinstance(ev, h11.Request):
                        request_event = ev
                        break
                    if ev is h11.NEED_DATA:
                        break

            def drain_h11_events():
                while True:
                    ev = conn.next_event()
                    if isinstance(ev, h11.Data):
                        queue.put_nowait(
                            {
                                "type": "http.request",
                                "body": bytes(ev.data),
                                "more_body": True,
                            }
                        )
                    elif isinstance(ev, h11.EndOfMessage):
                        queue.put_nowait(
                            {
                                "type": "http.request",
                                "body": b"",
                                "more_body": False,
                            }
                        )
                        return True
                    else:
                        return False

            body_eof = drain_h11_events()

            async def reader_pump():
                nonlocal body_eof, disconnected
                try:
                    while True:
                        data = await reader.read(4096)
                        if not data:
                            break
                        if not body_eof:
                            conn.receive_data(data)
                            body_eof = drain_h11_events()
                except OSError:
                    pass
                finally:
                    disconnected = True
                    queue.put_nowait({"type": "http.disconnect"})

            async def receive():
                if disconnected and queue.empty():
                    return {"type": "http.disconnect"}
                return await queue.get()

            async def send(message):
                if disconnected:
                    if spec_version == "2.4":
                        raise ConnectionResetError("client disconnected")
                    return
                try:
                    if message["type"] == "http.response.start":
                        headers = list(message.get("headers", []))
                        if not any(
                            k.lower() in (b"content-length", b"transfer-encoding")
                            for k, _ in headers
                        ):
                            headers.append((b"transfer-encoding", b"chunked"))
                        raw = conn.send(
                            h11.Response(status_code=message["status"], headers=headers)
                        )
                        writer.write(raw)
                        await writer.drain()
                    elif message["type"] == "http.response.body":
                        body = message.get("body", b"")
                        if body:
                            writer.write(conn.send(h11.Data(data=body)))
                        if not message.get("more_body", False):
                            writer.write(conn.send(h11.EndOfMessage()))
                        await writer.drain()
                except OSError:
                    if spec_version == "2.4":
                        raise

            scope = {
                "type": "http",
                "asgi": {"version": "3.0", "spec_version": spec_version},
                "http_version": "1.1",
                "method": request_event.method.decode("ascii"),
                "path": request_event.target.decode("ascii"),
                "headers": [(k.lower(), v) for k, v in request_event.headers],
            }
            pump_task = asyncio.create_task(reader_pump())
            try:
                await app(scope, receive, send)
            except BaseException as exc:
                app_errors.append(exc)
            finally:
                pump_task.cancel()
                await asyncio.gather(pump_task, return_exceptions=True)
                writer.close()
                try:
                    await writer.wait_closed()
                except OSError:
                    pass
                app_done.set()

        server = await asyncio.start_server(handle_client, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        return server, port, app_done, app_errors

    # 1. Real TCP disconnect cleanup on ASGI 2.3 (cooperative SSE/StreamResponse
    #    through @middleware) and ASGI 2.4 (send() raising ConnectionResetError).
    for spec_version in ("2.3", "2.4"):
        cleaned = asyncio.Event()

        @request_response
        async def stream_app(request: Request) -> Response:
            async def gen():
                try:
                    yield b"chunk-1"
                    while True:
                        await asyncio.sleep(0.01)
                        yield b"tick"
                finally:
                    cleaned.set()

            return StreamResponse(gen(), content_type="text/plain")

        server, port, app_done, app_errors = await start_h11_asgi_server(
            asgi_passthrough(stream_app), spec_version=spec_version
        )
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(
                f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode()
            )
            await writer.drain()
            buf = bytearray()
            while b"chunk-1" not in buf:
                part = await asyncio.wait_for(reader.read(4096), timeout=3)
                assert part, "server closed before chunk-1"
                buf.extend(part)
            writer.close()
            await writer.wait_closed()
            await asyncio.wait_for(cleaned.wait(), timeout=3)
            await asyncio.wait_for(app_done.wait(), timeout=3)
            if spec_version == "2.3":
                assert app_errors == []
            else:
                assert all(isinstance(e, ConnectionResetError) for e in app_errors)
        finally:
            server.close()
            await server.wait_closed()

    # 2. Real TCP HTTP/1.1 chunked duplex POST + multi-Set-Cookie through @middleware.
    c1 = "a=1; Expires=Wed, 21 Oct 2015 07:28:00 GMT; Path=/"
    c2 = "b=2; Path=/; HttpOnly"

    @middleware
    async def add_cookie(request, next_call):
        resp = await next_call(request)
        resp.headers.append("Set-Cookie", c2)
        return resp

    @request_response
    async def duplex_echo(request: Request) -> Response:
        async def gen():
            async for chunk in request.stream():
                if chunk:
                    yield chunk.upper()

        resp = StreamResponse(gen(), content_type="text/plain")
        resp.headers.append("Set-Cookie", c1)
        return resp

    server, port, app_done, app_errors = await start_h11_asgi_server(
        add_cookie(duplex_echo), spec_version="2.3"
    )
    try:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        writer.write(
            (
                f"POST /duplex HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
                "Transfer-Encoding: chunked\r\nConnection: close\r\n\r\n"
                "6\r\nhello-\r\n"
            ).encode()
        )
        await writer.drain()
        buf = bytearray()
        while b"HELLO-" not in buf:
            part = await asyncio.wait_for(reader.read(4096), timeout=3)
            assert part, "server closed before chunk 1 echoed"
            buf.extend(part)
        writer.write(b"5\r\nworld\r\n0\r\n\r\n")
        await writer.drain()
        while True:
            part = await asyncio.wait_for(reader.read(4096), timeout=3)
            if not part:
                break
            buf.extend(part)
        writer.close()
        await writer.wait_closed()
        await asyncio.wait_for(app_done.wait(), timeout=3)
        assert app_errors == []

        client_h11 = h11.Connection(h11.CLIENT)
        client_h11.send(
            h11.Request(
                method="POST",
                target="/duplex",
                headers=[
                    ("host", f"127.0.0.1:{port}"),
                    ("transfer-encoding", "chunked"),
                ],
            )
        )
        client_h11.send(h11.EndOfMessage())
        client_h11.receive_data(bytes(buf))
        client_h11.receive_data(b"")
        resp_ev = client_h11.next_event()
        assert isinstance(resp_ev, h11.Response)
        assert resp_ev.status_code == 200
        set_cookies = [
            v.decode("latin-1")
            for k, v in resp_ev.headers
            if k.lower() == b"set-cookie"
        ]
        assert set_cookies == [c1, c2]
        body_parts = []
        while True:
            ev = client_h11.next_event()
            if isinstance(ev, h11.Data):
                body_parts.append(bytes(ev.data))
            elif isinstance(ev, h11.EndOfMessage):
                break
            else:
                pytest.fail(f"Unexpected h11 event before EndOfMessage: {ev!r}")
        assert b"".join(body_parts) == b"HELLO-WORLD"
    finally:
        server.close()
        await server.wait_closed()


@pytest.mark.asyncio
async def test_asgi_is_disconnected_non_consuming_upload_probe():
    boundary = "----BaizeTestBoundary123"
    multipart_payload = (
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="field"\r\n\r\n'
        "hello-world\r\n"
        f"--{boundary}\r\n"
        'Content-Disposition: form-data; name="file"; filename="sample.txt"\r\n'
        "Content-Type: text/plain\r\n\r\n"
        "file-payload-bytes-0123456789\r\n"
        f"--{boundary}--\r\n"
    ).encode("utf-8")
    split = len(multipart_payload) // 3
    multipart_chunks = [
        multipart_payload[:split],
        multipart_payload[split : split * 2],
        multipart_payload[split * 2 :],
    ]

    for upload_kind in ("multipart", "chunked"):
        if upload_kind == "multipart":
            chunks = multipart_chunks
            headers = [
                (
                    b"content-type",
                    f"multipart/form-data; boundary={boundary}".encode("latin-1"),
                ),
            ]
        else:
            chunks = [b"chunk-one-", b"chunk-two-", b"chunk-three"]
            headers = [(b"content-type", b"application/octet-stream")]

        events = [
            {
                "type": "http.request",
                "body": c,
                "more_body": i < len(chunks) - 1,
            }
            for i, c in enumerate(chunks)
        ]
        incoming = iter(events)
        disconnect_ready = asyncio.Event()
        response_sent = asyncio.Event()

        async def receive():
            msg = next(incoming, None)
            if msg is not None:
                return msg
            await disconnect_ready.wait()
            return {"type": "http.disconnect"}

        probed_before_read = None
        probed_after_eof = None

        async def app(scope, recv, send):
            nonlocal probed_before_read, probed_after_eof
            request = Request(scope, recv, send)
            await send_http_start(send, 200, [(b"content-type", b"text/plain")])
            probed_before_read = await request.is_disconnected()
            if upload_kind == "multipart":
                form = await request.form
                field_val = form["field"]
                upload = form["file"]
                assert isinstance(upload, UploadFile)
                file_bytes = await upload.aread()
                await request.close()
                result = f"{field_val}:{file_bytes.decode()}".encode()
            else:
                result = b"".join([c async for c in request.stream()])
            await send_http_body(send, result)
            await response_sent.wait()
            disconnect_ready.set()
            await asyncio.sleep(0)
            probed_after_eof = await request.is_disconnected()

        sent = []

        async def send(msg):
            sent.append(msg)
            if msg["type"] == "http.response.body" and msg.get("more_body") is False:
                response_sent.set()

        scope = {
            "type": "http",
            "method": "POST",
            "path": "/upload",
            "headers": headers,
        }
        await asyncio.wait_for(
            asgi_passthrough(app)(scope, receive, send),
            timeout=3,
        )
        assert probed_before_read is False
        assert probed_after_eof is True
        body = b"".join(m["body"] for m in sent if m["type"] == "http.response.body")
        if upload_kind == "multipart":
            assert body == b"hello-world:file-payload-bytes-0123456789"
        else:
            assert body == b"chunk-one-chunk-two-chunk-three"

    # Unwrapped raw Request retains exact HEAD behavior.
    raw_events = iter([{"type": "http.disconnect"}])

    async def raw_recv():
        return next(raw_events)

    raw_req = Request({"type": "http", "method": "GET", "headers": []}, raw_recv)
    assert await raw_req.is_disconnected() is True


@pytest.mark.asyncio
async def test_asgi_shared_receive_busy_probe_yields_to_watcher():
    """
    _SharedReceive.probe_disconnect() must yield when _reading is busy so a
    default StreamResponse polling request.is_disconnected() with non-suspending
    send() cannot starve the disconnect watcher (bounded or unbounded), while
    still preserving bounded backpressure and unread request body chunks.
    """
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "headers": [],
    }

    # 1. Bounded and unbounded streams stop promptly once disconnect is ready
    #    even when watcher holds _reading=True and send() does not suspend.
    for unbounded in (False, True):
        watcher_started = asyncio.Event()
        disconnect_ready = asyncio.Event()
        chunks_sent = 0

        @request_response
        async def view(request: Request):
            async def gen():
                nonlocal chunks_sent
                await watcher_started.wait()
                i = 0
                while unbounded or i < 200:
                    if i == 1:
                        disconnect_ready.set()
                    if await request.is_disconnected():
                        break
                    chunks_sent += 1
                    i += 1
                    yield b"x"

            return StreamResponse(gen())

        async def receive():
            watcher_started.set()
            await disconnect_ready.wait()
            return {"type": "http.disconnect"}

        async def fast_send(msg):
            pass

        await asyncio.wait_for(view(scope, receive, fast_send), timeout=2)
        assert 1 <= chunks_sent <= 3

    # 2. When an unread upload chunk is buffered (not _can_peek()), polling
    #    is_disconnected() yields safely without consuming body frames or
    #    calling raw receive() past the bounded 1-chunk buffer.
    raw_calls = 0
    incoming = [
        {"type": "http.request", "body": b"hello ", "more_body": True},
        {"type": "http.request", "body": b"world", "more_body": False},
    ]

    async def upload_receive():
        nonlocal raw_calls
        raw_calls += 1
        if incoming:
            return incoming.pop(0)
        await asyncio.Future()

    shared = share_receive(upload_receive)
    req = Request(scope, shared)
    # First probe buffers chunk 1 (more_body=True) and returns False.
    assert await req.is_disconnected() is False
    assert raw_calls == 1
    # Subsequent probes see not _can_peek() and must NOT call raw receive() again.
    assert await req.is_disconnected() is False
    assert await req.is_disconnected() is False
    assert raw_calls == 1
    # Full uploaded body is still intact.
    assert await req.body == b"hello world"
    assert raw_calls == 2


@pytest.mark.asyncio
async def test_asgi_response_list_headers_respects_mutable_headers_subclass_hooks():
    """
    BaseResponse.list_headers(as_bytes=True) emits repeated Set-Cookie headers for
    ordinary MutableHeaders and third-party multimaps, respects subclass items() /
    __getitem__() / __iter__() / getlist() / multi_items() hooks, and never
    implicitly re-expands Set-Cookie entries omitted by items() or __getitem__().
    """
    import httpx

    from baize.datastructures import MutableHeaders

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "headers": [],
    }

    class FilteredItemsHeaders(MutableHeaders):
        def items(self):
            return [
                (k, "REDACTED" if k == "x-token" else v)
                for k, v in super().items()
                if k != "x-secret"
            ]

    class KeepOnlyLastCookieItems(MutableHeaders):
        def items(self):
            return [(k, v) for k, v in super().items()]

    class ExcludeCookiesItems(MutableHeaders):
        def items(self):
            return [(k, v) for k, v in super().items() if k != "set-cookie"]

    class RedactCookiesItems(MutableHeaders):
        def items(self):
            return [
                (k, "REDACTED" if k == "set-cookie" else v) for k, v in super().items()
            ]

    class RedactViaGetItem(MutableHeaders):
        def __getitem__(self, key: str) -> str:
            if key.lower() in ("x-token", "set-cookie"):
                return "REDACTED"
            return super().__getitem__(key)

    class ExcludeSecretKeyViaIter(MutableHeaders):
        def __iter__(self):
            return (k for k in super().__iter__() if k != "x-secret")

    class ExcludeCookiesViaIter(MutableHeaders):
        def __iter__(self):
            return (k for k in super().__iter__() if k != "set-cookie")

    class FilterViaGetlist(MutableHeaders):
        def getlist(self, key: str):
            if key.lower() == "x-secret":
                return []
            return [
                "REDACTED" if key.lower() == "x-token" else v
                for v in super().getlist(key)
                if not (key.lower() == "set-cookie" and "secret" in v)
            ]

    class FilterViaMultiItems(MutableHeaders):
        def multi_items(self):
            return [
                (k, "REDACTED" if k == "x-token" else v)
                for k, v in super().multi_items()
                if k != "x-secret" and not (k == "set-cookie" and "secret" in v)
            ]

    raw = [
        ("x-secret", "do-not-send"),
        ("x-token", "raw-token"),
        ("x-public", "ok"),
        ("set-cookie", "secret=1"),
        ("set-cookie", "theme=dark"),
    ]
    raw_secret_last = [
        ("x-secret", "do-not-send"),
        ("x-token", "raw-token"),
        ("set-cookie", "theme=dark"),
        ("set-cookie", "lang=en"),
        ("set-cookie", "secret=1"),
    ]

    async def send_headers(resp):
        sent = []

        async def send(msg):
            sent.append(msg)

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        await resp(scope, receive, send)
        return sent[0]["headers"]

    # 1. Ordinary MutableHeaders emits repeated Set-Cookie headers normally.
    r_plain = PlainTextResponse(
        "ok", headers=[("set-cookie", "a=1"), ("set-cookie", "b=2")]
    )
    h_plain = await send_headers(r_plain)
    assert [v for k, v in h_plain if k == b"set-cookie"] == [b"a=1", b"b=2"]

    # 2. items() returning only the last cookie removes the earlier sensitive cookie
    #    (MUST NOT re-expand hidden secret=1 from getlist()).
    r_last = PlainTextResponse("ok")
    r_last.headers = KeepOnlyLastCookieItems(raw)
    h_last = await send_headers(r_last)
    assert [v for k, v in h_last if k == b"set-cookie"] == [b"theme=dark"]

    # 3. items() excluding x-secret & redacting x-token respects items() verbatim
    #    and never adds back omitted secret=1 cookie.
    r_items = PlainTextResponse("ok")
    r_items.headers = FilteredItemsHeaders(raw)
    h_items = await send_headers(r_items)
    assert (b"x-secret", b"do-not-send") not in h_items
    assert (b"x-token", b"raw-token") not in h_items
    assert (b"x-token", b"REDACTED") in h_items
    assert (b"x-public", b"ok") in h_items
    assert [v for k, v in h_items if k == b"set-cookie"] == [b"theme=dark"]

    # 4. items() excluding set-cookie sends zero set-cookie headers.
    r_excl = PlainTextResponse("ok")
    r_excl.headers = ExcludeCookiesItems(raw)
    h_excl = await send_headers(r_excl)
    assert [v for k, v in h_excl if k == b"set-cookie"] == []

    # 5. items() redacting set-cookie sends only the redacted value.
    r_redact = PlainTextResponse("ok")
    r_redact.headers = RedactCookiesItems(raw)
    h_redact = await send_headers(r_redact)
    assert [v for k, v in h_redact if k == b"set-cookie"] == [b"REDACTED"]

    # 6. __getitem__() redacting x-token and set-cookie is never bypassed.
    r_getitem = PlainTextResponse("ok")
    r_getitem.headers = RedactViaGetItem(raw)
    h_getitem = await send_headers(r_getitem)
    assert (b"x-token", b"REDACTED") in h_getitem
    assert (b"x-token", b"raw-token") not in h_getitem
    assert [v for k, v in h_getitem if k == b"set-cookie"] == [b"REDACTED"]

    # 7. __iter__() excluding x-secret drops x-secret while keeping double Set-Cookie;
    #    excluding set-cookie drops all Set-Cookie entries.
    r_iter = PlainTextResponse("ok")
    r_iter.headers = ExcludeSecretKeyViaIter(raw)
    h_iter = await send_headers(r_iter)
    assert (b"x-secret", b"do-not-send") not in h_iter
    assert [v for k, v in h_iter if k == b"set-cookie"] == [b"secret=1", b"theme=dark"]

    r_iter_nc = PlainTextResponse("ok")
    r_iter_nc.headers = ExcludeCookiesViaIter(raw)
    h_iter_nc = await send_headers(r_iter_nc)
    assert [v for k, v in h_iter_nc if k == b"set-cookie"] == []

    # 8. getlist() filtering drops sensitive cookie even when LAST, drops x-secret,
    #    redacts x-token, and preserves multiple safe Set-Cookie headers.
    r_getlist = PlainTextResponse("ok")
    r_getlist.headers = FilterViaGetlist(raw_secret_last)
    h_getlist = await send_headers(r_getlist)
    assert (b"x-secret", b"do-not-send") not in h_getlist
    assert (b"x-token", b"REDACTED") in h_getlist
    assert [v for k, v in h_getlist if k == b"set-cookie"] == [
        b"theme=dark",
        b"lang=en",
    ]

    # 9. multi_items() explicitly filters sensitive cookie and preserves multiple safe ones.
    r_multi = PlainTextResponse("ok")
    r_multi.headers = FilterViaMultiItems(raw_secret_last)
    h_multi = await send_headers(r_multi)
    assert (b"x-secret", b"do-not-send") not in h_multi
    assert (b"x-token", b"REDACTED") in h_multi
    assert [v for k, v in h_multi if k == b"set-cookie"] == [b"theme=dark", b"lang=en"]

    # 10. Third-party multimap (httpx.Headers) preserves repeated Set-Cookie headers.
    r_ext = PlainTextResponse("ok")
    r_ext.headers = httpx.Headers([("set-cookie", "a=1"), ("set-cookie", "b=2")])  # type: ignore[assignment]
    h_ext = await send_headers(r_ext)
    assert [v for k, v in h_ext if k == b"set-cookie"] == [b"a=1", b"b=2"]


@pytest.mark.asyncio
async def test_asgi_headers_subclass_append_redaction_virtual_ct_and_clear():
    """
    ASGI responses honor subclass __getitem__ during append() (never emitting a
    redacted raw value), honor virtual Content-Type in SmallResponse.__call__()
    via __contains__, and honor custom __delitem__ during clear().
    """
    from baize.datastructures import MutableHeaders

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "headers": [],
    }

    async def send_headers(resp):
        sent = []

        async def send(msg):
            sent.append(msg)

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        await resp(scope, receive, send)
        return sent[0]["headers"]

    # 1. append() uses public __getitem__ so redacted raw secret is never emitted.
    class RedactSecretValue(MutableHeaders):
        def __getitem__(self, key: str) -> str:
            val = super().__getitem__(key)
            return "REDACTED" if val == "secret" else val

    r1 = PlainTextResponse("ok")
    r1.headers = RedactSecretValue([("x-token", "secret")])
    r1.headers.append("x-token", "extra")
    h1 = await send_headers(r1)
    assert (b"x-token", b"REDACTED, extra") in h1
    assert all(b"secret" not in v for _, v in h1)

    # 2. Virtual Content-Type supplied via __getitem__ is seen by `"content-type" not in self.headers`
    #    and NOT overwritten by SmallResponse.__call__().
    class VirtualContentType(MutableHeaders):
        def __getitem__(self, key: str) -> str:
            if key.lower() == "content-type":
                return "application/vnd.custom"
            return super().__getitem__(key)

        def __iter__(self):
            yield "content-type"
            for key in super().__iter__():
                if key != "content-type":
                    yield key

    r2 = PlainTextResponse("ok")
    r2.headers = VirtualContentType()
    h2 = await send_headers(r2)
    assert [v for k, v in h2 if k == b"content-type"] == [b"application/vnd.custom"]

    # 3. Mirrored-store subclass cleared via clear() invokes __delitem__ and emits
    #    no stale headers.
    class MirroredHeaders(MutableHeaders):
        def __init__(self, headers=None):
            self._mirror = {}
            super().__init__(headers)
            for k, v in super().items():
                self._mirror[k] = v

        def __setitem__(self, key: str, value: str) -> None:
            super().__setitem__(key, value)
            self._mirror[key.lower()] = value

        def __delitem__(self, key: str) -> None:
            super().__delitem__(key)
            self._mirror.pop(key.lower(), None)

        def items(self):
            return list(self._mirror.items())

    r3 = PlainTextResponse("ok")
    r3.headers = MirroredHeaders([("x-secret", "do-not-send")])
    r3.headers.clear()
    h3 = await send_headers(r3)
    assert all(k != b"x-secret" for k, _ in h3)


@pytest.mark.asyncio
async def test_asgi_filtered_httpx_headers_subclass_end_to_end():
    class FilteredHttpxHeaders(httpx.Headers):
        def items(self):
            return [
                (k, v)
                for k, v in super().items()
                if k.lower() not in ("x-internal", "set-cookie")
            ] + [("set-cookie", "theme=dark")]

    raw = [
        ("X-Internal", "secret"),
        ("X-Public", "ok"),
        ("Set-Cookie", "secret=1; HttpOnly"),
        ("Set-Cookie", "theme=dark"),
    ]
    scope = {"type": "http", "method": "GET", "path": "/", "headers": []}

    async def run_asgi(app):
        messages = []

        async def receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        async def send(msg):
            messages.append(msg)

        await app(scope, receive, send)
        start = next(m for m in messages if m["type"] == "http.response.start")
        body = b"".join(
            m.get("body", b"") for m in messages if m["type"] == "http.response.body"
        )
        return start["headers"], body

    # 1. Filtered httpx.Headers passed to response constructor.
    hdrs1, body1 = await run_asgi(
        PlainTextResponse("hello", headers=FilteredHttpxHeaders(raw))
    )
    assert body1 == b"hello"
    lower1 = [(k.lower(), v) for k, v in hdrs1]
    assert all(k != b"x-internal" for k, _ in lower1)
    assert (b"x-public", b"ok") in lower1
    assert [v for k, v in lower1 if k == b"set-cookie"] == [b"theme=dark"]

    # 2. Filtered httpx.Headers assigned directly to response.headers.
    resp2 = PlainTextResponse("hello")
    resp2.headers = FilteredHttpxHeaders(raw)  # type: ignore[assignment]
    hdrs2, body2 = await run_asgi(resp2)
    assert body2 == b"hello"
    lower2 = [(k.lower(), v) for k, v in hdrs2]
    assert all(k != b"x-internal" for k, _ in lower2)
    assert (b"x-public", b"ok") in lower2
    assert [v for k, v in lower2 if k == b"set-cookie"] == [b"theme=dark"]

    # 3. Native httpx.Headers preserves repeated Set-Cookie on ASGI wire.
    hdrs3, _ = await run_asgi(PlainTextResponse("hello", headers=httpx.Headers(raw)))
    assert [v for k, v in hdrs3 if k.lower() == b"set-cookie"] == [
        b"secret=1; HttpOnly",
        b"theme=dark",
    ]
