import gc
import json
import sys
import tempfile
import threading
import time
import weakref
from contextvars import ContextVar
from email.parser import BytesParser
from io import BytesIO, StringIO
from inspect import cleandoc
from pathlib import Path
from typing import Callable, Generator
from wsgiref.handlers import SimpleHandler
from wsgiref.util import setup_testing_defaults
from wsgiref.validate import validator

import httpx
import pytest

from baize.datastructures import Address, FormData, Headers, MutableHeaders, UploadFile
from baize.exceptions import (
    HTTPException,
    MalformedJSON,
    MalformedMultipart,
    RequestEntityTooLarge,
    UnsupportedMediaType,
)
from baize.typing import ServerSentEvent
from baize.wsgi import (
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
    decorator,
    middleware,
    NextRequest,
    NextResponse,
    request_response,
    stream_write,
)


def test_request_environ_interface():
    """
    A Request can be instantiated with a environ, and presents a `Mapping`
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
    assert request != dict({"type": "http", "method": "GET", "path": "/abc/"})


def test_request_url():
    def app(environ, start_response):
        request = Request(environ)
        response = PlainTextResponse(request.method + " " + str(request.url))
        return response(environ, start_response)

    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(app)
    ) as client:
        response = client.get("/123?a=abc")
        assert response.text == "GET http://testserver/123?a=abc"

        response = client.get("https://example.org:123/")
        assert response.text == "GET https://example.org:123/"


def test_request_query_params():
    def app(environ, start_response):
        request = Request(environ)
        params = dict(request.query_params)
        response = JSONResponse({"params": params})
        return response(environ, start_response)

    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(app)
    ) as client:
        response = client.get("/?a=123&b=456")
        assert response.json() == {"params": {"a": "123", "b": "456"}}


def test_request_headers():
    def app(environ, start_response):
        request = Request(environ)
        headers = dict(request.headers)
        headers.pop("user-agent")  # this is httpx version, delete it
        response = JSONResponse({"headers": headers})
        return response(environ, start_response)

    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(app)
    ) as client:
        response = client.get("/", headers={"host": "example.org"})
        assert response.json() == {
            "headers": {
                "host": "example.org",
                "accept-encoding": "gzip, deflate",
                "accept": "*/*",
                "connection": "keep-alive",
            }
        }


def test_request_client():
    def app(environ, start_response):
        request = Request(environ)
        response = JSONResponse(
            {"host": request.client.host, "port": request.client.port}
        )
        return response(environ, start_response)

    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(app)
    ) as client:
        response = client.get("/")
        assert response.json() == {"host": None, "port": None}

    request = Request({"REMOTE_ADDR": "127.0.0.1", "REMOTE_PORT": "62124"})
    assert request.client == Address("127.0.0.1", 62124)


def test_request_body():
    def app(environ, start_response):
        request = Request(environ)
        body = request.body
        response = JSONResponse({"body": body.decode()})
        return response(environ, start_response)

    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(app)
    ) as client:
        response = client.get("/")
        assert response.json() == {"body": ""}

        response = client.post("/", json={"a": "123"})
        inner_json = json.loads(response.json()["body"])
        assert inner_json == {"a": "123"}

        response = client.post("/", content="abc")
        assert response.json() == {"body": "abc"}


def test_request_stream():
    def app(environ, start_response):
        request = Request(environ)
        body = b""
        for chunk in request.stream():
            body += chunk
        response = PlainTextResponse(body)
        return response(environ, start_response)

    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(app)
    ) as client:
        response = client.get("/")
        assert response.text == ""

        response = client.post("/", json={"a": "123"})
        assert response.json() == {"a": "123"}

        response = client.post("/", content="abc")
        assert response.text == "abc"


def test_request_form_urlencoded():
    def app(environ, start_response):
        request = Request(environ)
        form = request.form
        response = JSONResponse({"form": dict(form)})
        return response(environ, start_response)
        request.close()

    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(app)
    ) as client:
        response = client.post("/", data={"abc": "123 @"})
        assert response.json() == {"form": {"abc": "123 @"}}

        with pytest.raises(UnsupportedMediaType):
            response = client.post(
                "/", data={"abc": "123 @"}, headers={"content-type": "application/json"}
            )


def test_request_multipart_form():
    def app(environ, start_response):
        request = Request(environ)
        form = request.form
        file = form["file-key"]
        assert isinstance(file, UploadFile)
        assert file.read() == b"temporary file"
        response = JSONResponse({"file": file.filename})
        request.close()
        return response(environ, start_response)

    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(app)
    ) as client:
        with tempfile.SpooledTemporaryFile(1024) as file:
            file.write(b"temporary file")
            file.seek(0, 0)
            response = client.post("/", data={"abc": "123 @"}, files={"file-key": file})
            assert response.json() == {"file": "None"}

        with pytest.raises(MalformedMultipart):
            response = client.post(
                "/", content=b"xxxx", headers={"content-type": "multipart/form-data"}
            )


def test_request_multipart_form_limit():
    class FRequest(Request):
        def _parse_multipart(self, boundary: bytes, charset: str) -> FormData:
            from baize.multipart_helper import parse_stream as parse_multipart

            return FormData(
                parse_multipart(
                    self.stream(),
                    boundary,
                    charset,
                    file_factory=UploadFile,
                    max_form_parts=2,
                    max_form_memory_size=1024,
                )
            )

    def app(environ, start_response):
        FRequest(environ).form

    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(app)
    ) as client:
        with pytest.raises(RequestEntityTooLarge):
            with tempfile.SpooledTemporaryFile(1024) as file:
                file.write(b"temporary file")
                file.seek(0, 0)
                client.post(
                    "/", data={"part1": "1", "part2": "2"}, files={"file-key": file}
                )

        with pytest.raises(RequestEntityTooLarge):
            with tempfile.SpooledTemporaryFile(1024) as file:
                file.write(b"temporary file")
                file.seek(0, 0)
                client.post("/", data={"abc": "*" * 2048}, files={"file-key": file})


def test_request_body_then_stream():
    def app(environ, start_response):
        request = Request(environ)
        body = request.body
        chunks = b""
        for chunk in request.stream():
            chunks += chunk
        response = JSONResponse({"body": body.decode(), "stream": chunks.decode()})
        return response(environ, start_response)

    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(app)
    ) as client:
        response = client.post("/", content="abc")
        assert response.json() == {"body": "abc", "stream": "abc"}


def test_request_stream_then_body():
    def app(environ, start_response):
        request = Request(environ)
        chunks = b""
        for chunk in request.stream():
            chunks += chunk
        try:
            body = request.body
        except RuntimeError:
            body = b"<stream consumed>"
        response = JSONResponse({"body": body.decode(), "stream": chunks.decode()})
        return response(environ, start_response)

    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(app)
    ) as client:
        response = client.post("/", content="abc")
        assert response.json() == {"body": "<stream consumed>", "stream": "abc"}


def test_request_json():
    def app(environ, start_response):
        request = Request(environ)
        data = request.json
        response = JSONResponse({"json": data})
        return response(environ, start_response)

    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(app)
    ) as client:
        response = client.post("/", json={"a": "123"})
        assert response.json() == {"json": {"a": "123"}}

        with pytest.raises(UnsupportedMediaType):
            response = client.post(
                "/",
                data={"abc": "123 @"},
                headers={"content-type": "application/x-www-form-urlencoded"},
            )

        with pytest.raises(MalformedJSON):
            response = client.post(
                "/", content=b"abc", headers={"content-type": "application/json"}
            )


def test_request_accpet():
    data = "hello world"

    def app(environ, start_response):
        request = Request(environ)
        if request.accepts("application/json"):
            response = JSONResponse({"data": data})
        else:
            response = PlainTextResponse(data)
        return response(environ, start_response)

    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(app)
    ) as client:
        response = client.get("/", headers={"Accept": "application/json"})
        assert response.json() == {"data": data}


# ######################################################################################
# ################################# Responses tests ####################################
# ######################################################################################


def test_unknown_status():
    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(Response(600))
    ) as client:
        response = client.get("/")
        assert response.status_code == 600


def test_redirect_response():
    def app(environ, start_response):
        if environ["PATH_INFO"] == "/":
            response = PlainTextResponse("hello, world")
        else:
            response = RedirectResponse("/")
        return response(environ, start_response)

    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(app)
    ) as client:
        response = client.get("/redirect", follow_redirects=True)
        assert response.text == "hello, world"
        assert response.url == "http://testserver/"


def test_stream_response():
    def generator(num: int) -> Generator[bytes, None, None]:
        for i in range(num):
            yield str(i).encode("utf-8")

    with httpx.Client(
        transport=httpx.WSGITransport(StreamResponse(generator(10))),
        base_url="http://testServer/",
    ) as client:
        response = client.get("/")
        assert response.content == b"".join(str(i).encode("utf-8") for i in range(10))


README = """\
# BáiZé

Powerful and exquisite WSGI/ASGI framework/toolkit.

The minimize implementation of methods required in the Web framework. No redundant implementation means that you can freely customize functions without considering the conflict with baize's own implementation.

Under the ASGI/WSGI protocol, the interface of the request object and the response object is almost the same, only need to add or delete `await` in the appropriate place. In addition, it should be noted that ASGI supports WebSocket but WSGI does not.
"""


def test_file_response(tmp_path: Path):
    filepath = tmp_path / "README.txt"
    filepath.write_bytes(README.encode("utf8"))
    file_response = FileResponse(str(filepath))
    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(file_response)
    ) as client:
        response = client.get("/")
        assert response.status_code == 200
        assert response.headers["content-length"] == str(len(README.encode("utf8")))
        assert response.text == README

        response = client.head("/")
        assert response.status_code == 200
        assert response.headers["content-length"] == str(len(README.encode("utf8")))
        assert response.content == b""

        response = client.get("/", headers={"Range": "bytes=0-100"})
        assert response.status_code == 206
        assert response.headers["content-length"] == str(101)
        assert response.content == README.encode("utf8")[:101]

        response = client.head("/", headers={"Range": "bytes=0-100"})
        assert response.status_code == 206
        assert response.headers["content-length"] == str(101)
        assert response.content == b""

        response = client.get("/", headers={"Range": "bytes=0-100, 200-300"})
        assert response.status_code == 206
        assert response.headers["content-length"] == str(370)

        response = client.head("/", headers={"Range": "bytes=0-100, 200-300"})
        assert response.status_code == 206
        assert response.headers["content-length"] == str(370)
        assert response.content == b""

        response = client.head(
            "/",
            headers={
                "Range": "bytes=200-300",
                "if-range": response.headers["etag"][:-1],
            },
        )
        assert response.status_code == 200
        response = client.head(
            "/",
            headers={
                "Range": "bytes=200-300",
                "if-range": response.headers["etag"],
            },
        )
        assert response.status_code == 206

        response = client.head("/", headers={"Range": "bytes: 0-1000"})
        assert response.status_code == 400

        response = client.head(
            "/",
            headers={
                "Range": f"bytes={len(README.encode('utf8')) + 1}-{len(README.encode('utf8')) + 12}"
            },
        )
        assert response.status_code == 416
        assert response.headers["Content-Range"] == f"*/{len(README.encode('utf8'))}"


def test_file_response_with_directory(tmp_path: Path):
    with pytest.raises(IsADirectoryError):
        FileResponse(str(tmp_path))


def test_file_response_with_download_name(tmp_path: Path):
    filepath = tmp_path / "README"
    filepath.write_bytes(README.encode("utf8"))
    file_response = FileResponse(str(filepath), download_name="README.txt")
    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(file_response)
    ) as client:
        response = client.get("/")
        assert (
            response.headers["content-disposition"]
            == "attachment; filename=\"README.txt\"; filename*=utf-8''README.txt"
        )


def test_send_event_response():
    def send_events() -> Generator[ServerSentEvent, None, None]:
        yield ServerSentEvent(data="hello\nworld")
        time.sleep(0.2)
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

    with httpx.Client(
        transport=httpx.WSGITransport(
            SendEventResponse(send_events(), ping_interval=0.1)
        ),
        base_url="http://testServer/",
    ) as client:
        with client.stream("GET", "/") as resp:
            resp.raise_for_status()
            events = ""
            for line in resp.iter_lines():
                events += line + "\n"
            assert events.replace(": ping\n\n", "") == expected_events

    with httpx.Client(
        transport=httpx.WSGITransport(
            SendEventResponse(
                send_events(),
                headers={"custom-header": "value"},
                ping_interval=0.1,
            )
        ),
        base_url="http://testServer/",
    ) as client:
        with client.stream("GET", "/") as resp:
            resp.raise_for_status()
            assert resp.headers["custom-header"] == "value"
            events = ""
            for line in resp.iter_lines():
                events += line + "\n"
            assert events.replace(": ping\n\n", "") == expected_events


def test_send_event_response_raise_exception():
    def send_events() -> Generator[ServerSentEvent, None, None]:
        yield ServerSentEvent(data="hello\nworld")
        time.sleep(0.2)
        raise Exception("Something went wrong")

    with httpx.Client(
        transport=httpx.WSGITransport(
            SendEventResponse(send_events(), ping_interval=0.1)
        ),
        base_url="http://testServer/",
    ) as client:
        with client.stream("GET", "/") as resp:
            resp.raise_for_status()
            events = ""
            with pytest.raises(Exception, match="Something went wrong"):
                for line in resp.iter_lines():
                    events += line


def test_send_event_response_be_killed():
    killed = False

    def send_events() -> Generator[ServerSentEvent, None, None]:
        nonlocal killed

        try:
            for _ in range(10):
                yield ServerSentEvent(data="hello\nworld")
        finally:
            killed = True

    with httpx.Client(
        transport=httpx.WSGITransport(
            SendEventResponse(send_events(), ping_interval=0.1)
        ),
        base_url="http://testServer/",
    ) as client:
        with client.stream("GET", "/") as resp:
            resp.raise_for_status()
            resp.read()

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
# #################################### Route tests #####################################
# ######################################################################################


def test_router():
    @request_response
    def path(request: Request) -> Response:
        return JSONResponse(request.path_params)

    @request_response
    def redirect(request: Request) -> Response:
        return RedirectResponse("/cat")

    router = Router(
        ("/", PlainTextResponse("homepage")),
        ("/redirect", redirect),
        ("/{path}", path),
    )
    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(router)
    ) as client:
        assert client.get("/").text == "homepage"
        assert client.get("/baize").json() == {"path": "baize"}
        assert client.get("/baize/").status_code == 404
        assert client.get("/redirect").headers["location"] == "/cat"


def test_subpaths():
    @request_response
    def root(request: Request) -> Response:
        return PlainTextResponse(request.get("SCRIPT_NAME", ""))

    @request_response
    def path(request: Request) -> Response:
        return PlainTextResponse(request.get("PATH_INFO", ""))

    with httpx.Client(
        transport=httpx.WSGITransport(
            Subpaths(
                ("/frist", root),
                ("/latest", path),
            )
        ),
        base_url="http://testServer/",
    ) as client:
        assert client.get("/").status_code == 404
        assert client.get("/frist").text == "/frist"
        assert client.get("/latest").text == ""

    with httpx.Client(
        transport=httpx.WSGITransport(
            Subpaths(
                ("", path),
                ("/root", root),
            )
        ),
        base_url="http://testServer/",
    ) as client:
        assert client.get("/").text == "/"
        assert client.get("/root/").text == "/root/"


def test_hosts():
    with httpx.Client(
        transport=httpx.WSGITransport(
            Hosts(
                ("testServer", PlainTextResponse("testServer")),
                (".*", PlainTextResponse("default host")),
            )
        ),
        base_url="http://testServer/",
    ) as client:
        assert client.get("/", headers={"host": "testServer"}).text == "testServer"
        assert client.get("/", headers={"host": "hhhhhhh"}).text == "default host"
        assert client.get("/", headers={"host": "qwe\ndsf"}).text == "Invalid host"


@pytest.mark.parametrize(
    "app",
    [
        Files(Path(__file__).absolute().parent.parent / "baize"),
        Files(".", "baize"),
        Files(".", "baize", handle_404=PlainTextResponse("", 404)),
    ],
)
def test_files(app):
    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(app)
    ) as client:
        resp = client.get("/py.typed")
        assert resp.text == ""

        assert (
            client.get("/py.typed", headers={"if-none-match": resp.headers["etag"]})
        ).status_code == 304

        assert (
            client.get(
                "/py.typed", headers={"if-none-match": "W/" + resp.headers["etag"]}
            )
        ).status_code == 304

        assert (
            client.get("/py.typed", headers={"if-none-match": "*"})
        ).status_code == 304

        assert (
            client.get(
                "/py.typed",
                headers={"if-modified-since": resp.headers["last-modified"]},
            )
        ).status_code == 304

        assert (
            client.get(
                "/py.typed",
                headers={
                    "if-modified-since": resp.headers["last-modified"],
                    "if-none-match": resp.headers["etag"],
                },
            )
        ).status_code == 304

        if app.handle_404 is None:
            with pytest.raises(HTTPException):
                client.get("/")

            with pytest.raises(HTTPException):
                client.get("/%2E%2E/baize/%2E%2E/%2E%2E/README.md")

        else:
            assert client.get("/").status_code == 404


def test_pages(tmpdir):
    (tmpdir / "index.html").write_text(
        "<html><body>index</body></html>", encoding="utf8"
    )
    (tmpdir / "dir").mkdir()
    (tmpdir / "dir" / "index.html").write_text(
        "<html><body>dir index</body></html>", encoding="utf8"
    )

    app = Pages(tmpdir)
    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(app)
    ) as client:
        resp = client.get("/")
        assert resp.status_code == 200
        assert resp.text == "<html><body>index</body></html>"

        resp = client.get("/")
        assert resp.status_code == 200
        assert resp.text == "<html><body>index</body></html>"

        assert (
            client.get(
                "/", headers={"if-modified-since": resp.headers["last-modified"]}
            )
        ).status_code == 304

        assert (
            client.get("/", headers={"if-none-match": resp.headers["etag"]})
        ).status_code == 304

        assert (
            client.get(
                "/",
                headers={
                    "if-modified-since": resp.headers["last-modified"],
                    "if-none-match": resp.headers["etag"],
                },
            )
        ).status_code == 304

        resp = client.get("/dir")
        assert resp.status_code == 307
        assert resp.headers["location"] == "//testserver/dir/"

        with pytest.raises(HTTPException):
            client.get("/d")

    app = Pages(tmpdir, handle_404=PlainTextResponse("", 404))
    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(app)
    ) as client:
        assert client.get("/d").status_code == 404


# ######################################################################################
# ################################# Shortcut tests #####################################
# ######################################################################################


def test_request_response():
    @request_response
    def view(request: Request) -> Response:
        return PlainTextResponse(request.body)

    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(view)
    ) as client:
        assert client.get("/").text == ""
        assert client.post("/", content="hello").text == "hello"


def test_decorator():
    @decorator
    def decorator_func(
        request: Request, handler: Callable[[Request], Response]
    ) -> Response:
        response = handler(request)
        response.headers["X-Middleware"] = "1"
        return response

    @request_response
    @decorator_func
    def view(request: Request) -> Response:
        return PlainTextResponse(request.body)

    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(view)
    ) as client:
        assert client.get("/").headers["X-Middleware"] == "1"


def test_middleware():
    @middleware
    def m(
        request: NextRequest, handler: Callable[[NextRequest], NextResponse]
    ) -> Response:
        response = handler(request)
        response.headers["X-Middleware"] = "1"
        return response

    @m
    @request_response
    def view(request: Request) -> Response:
        return PlainTextResponse(request.body)

    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(view)
    ) as client:
        assert client.get("/").headers["X-Middleware"] == "1"


def test_next_request():
    def app(environ, start_response):
        request = NextRequest(environ, start_response)
        request["KEY"] = "VALUE"
        del request["KEY"]
        response = NextResponse.from_app(PlainTextResponse(""), request)
        return response(environ, start_response)

    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(app)
    ) as client:
        response = client.get("/")
        assert response.status_code == 200

    def read_body(environ, start_response):
        request = NextRequest(environ, start_response)
        request.body
        response = NextResponse.from_app(PlainTextResponse(""), request)
        return response(environ, start_response)

    with httpx.Client(
        base_url="http://testServer/", transport=httpx.WSGITransport(read_body)
    ) as client:
        with pytest.raises(RuntimeError):
            client.post("/", content="hello")


def _run_wsgi(app, *, environ=None):
    env = {"SCRIPT_NAME": "", "PATH_INFO": "/", "QUERY_STRING": ""}
    if environ is not None:
        env.update(environ)
    setup_testing_defaults(env)
    started = []

    def start_response(status, headers, exc_info=None):
        if exc_info is not None and started and started[-1][2]:
            raise exc_info[1].with_traceback(exc_info[2])
        started.append([status, list(headers), False])

        def write(data):
            if data:
                started[-1][2] = True

        return write

    body_iter = app(env, start_response)
    chunks = []
    try:
        for chunk in body_iter:
            if chunk and started:
                started[-1][2] = True
            chunks.append(chunk)
    finally:
        if hasattr(body_iter, "close"):
            body_iter.close()
    return started[-1][0], started[-1][1], b"".join(chunks)


def _run_wsgiref(app, *, path="/"):
    environ = {
        "REQUEST_METHOD": "GET",
        "SCRIPT_NAME": "",
        "PATH_INFO": path,
        "QUERY_STRING": "",
    }
    setup_testing_defaults(environ)
    stdout, stderr = BytesIO(), StringIO()
    handler = SimpleHandler(BytesIO(), stdout, stderr, environ, multithread=False)
    handler.run(app)
    return stdout.getvalue(), stderr.getvalue()


def test_wsgi_middleware_protocol_ordering_and_cleanup():
    from baize.wsgi.middleware import ensure_next

    assert list(ensure_next([b"a", b"b"])) == [b"a", b"b"]
    assert list(ensure_next([])) == []

    @middleware
    def passthrough(request, next_call):
        return next_call(request)

    # Reusable list, empty iterable, and generator all pass wsgiref.validate.
    for body_obj, expected in (
        ([b"a", b"b"], b"ab"),
        ([], b""),
        ((c for c in (b"x", b"y")), b"xy"),
    ):

        def app(environ, start_response, _body=body_obj):
            start_response("200 OK", [("Content-Type", "text/plain")])
            return _body

        _, _, body = _run_wsgi(validator(passthrough(passthrough(validator(app)))))
        assert body == expected

    # write() and body interleave in order (eager and deferred start_response).
    def write_app(environ, start_response):
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        write(b"1-")

        def gen():
            yield b"2-"
            write(b"3-")
            yield b"4"

        return gen()

    _, _, body = _run_wsgi(validator(passthrough(write_app)))
    assert body == b"1-2-3-4"

    def deferred_app(environ, start_response):
        def gen():
            yield b""
            write = start_response("200 OK", [("Content-Type", "text/plain")])
            write(b"w-")
            yield b"y"

        return gen()

    _, _, body = _run_wsgi(passthrough(deferred_app))
    assert body == b"w-y"

    # Protocol violations raise cleanly.
    def dup_start(environ, start_response):
        start_response("200 OK", [])
        start_response("200 OK", [])
        return []

    def no_start(environ, start_response):
        return []

    def chunk_before_start(environ, start_response):
        return [b"bad"]

    with pytest.raises(AssertionError):
        _run_wsgi(passthrough(dup_start))
    with pytest.raises(RuntimeError):
        _run_wsgi(passthrough(no_start))
    with pytest.raises(RuntimeError):
        _run_wsgi(passthrough(chunk_before_start))

    # Deterministic close on early close, replaced iterable, and discarded NextResponse.
    closed = []

    class TrackedBody:
        def __init__(self, name):
            self.name = name

        def __iter__(self):
            yield b"first"
            yield b"second"

        def close(self):
            closed.append(self.name)

    def tracked_app(environ, start_response):
        start_response("200 OK", [("Content-Type", "text/plain")])
        return TrackedBody("app")

    @middleware
    def replace_body(request, next_call):
        resp = next_call(request)
        resp.iterable = TrackedBody("replacement")
        return resp

    env = {}
    setup_testing_defaults(env)
    it = replace_body(tracked_app)(env, lambda s, h, e=None: (lambda _b: None))
    assert next(it) == b"first"
    it.close()
    assert closed == ["replacement", "app"]

    closed.clear()

    @middleware
    def discard_next(request, next_call):
        next_call(request)
        return PlainTextResponse("short-circuit")

    _, _, body = _run_wsgi(discard_next(tracked_app))
    assert body == b"short-circuit"
    assert closed == ["app"]


@pytest.mark.parametrize("layers", [1, 2])
def test_wsgi_middleware_exc_info_and_headers(layers):
    # Pre-commit exc_info replaces response while replaying outer security/header edits.
    def exc_app(environ, start_response):
        start_response(
            "200 OK",
            [
                ("Content-Type", "text/plain"),
                ("X-Frame-Options", "DENY"),
                ("X-Secret", "drop"),
                ("X-Private", "drop2"),
                ("Vary", "Accept-Encoding"),
                ("Set-Cookie", "old=0"),
            ],
        )

        def gen():
            try:
                raise RuntimeError("recover")
            except RuntimeError:
                write = start_response(
                    "500 Internal Server Error",
                    [
                        ("Content-Type", "text/plain"),
                        ("X-Frame-Options", "SAMEORIGIN"),
                        ("X-Internal", "leak"),
                        ("X-Secret", "leak2"),
                        ("X-Private", "leak3"),
                        ("Vary", "Cookie"),
                        ("Set-Cookie", "err=1"),
                    ],
                    sys.exc_info(),
                )
            write(b"a-")
            yield b"b"

        return gen()

    @middleware
    def secure(request, next_call):
        resp = next_call(request)
        resp.headers["X-Frame-Options"] = "DENY"
        resp.headers.pop("X-Internal", None)
        del resp.headers["X-Secret"]
        resp.headers.append("Vary", "Origin")
        resp.headers.append("Set-Cookie", "mw=1")
        return resp

    @middleware
    def outer(request, next_call):
        resp = next_call(request)
        del resp.headers["X-Private"]
        resp.set_cookie("outer", "2", path="/")
        return resp

    wrapped = secure(validator(exc_app))
    if layers == 2:
        wrapped = outer(wrapped)

    raw_out, raw_err = _run_wsgiref(validator(wrapped))
    assert raw_err == ""
    head, body = raw_out.split(b"\r\n\r\n", 1)
    status, raw_headers = head.split(b"\r\n", 1)
    assert status == b"HTTP/1.0 500 Internal Server Error"
    assert body == b"a-b"
    parsed = BytesParser().parsebytes(raw_headers + b"\r\n\r\n")
    assert parsed["x-frame-options"] == "DENY"
    assert "x-internal" not in parsed
    assert "x-secret" not in parsed
    assert parsed["vary"] == "Cookie, Origin"
    cookies = parsed.get_all("Set-Cookie")
    if layers == 1:
        assert cookies == ["err=1", "mw=1"]
    else:
        assert "x-private" not in parsed
        assert cookies == ["err=1", "mw=1", "outer=2; path=/; samesite=lax"]

    # Post-commit exc_info re-raises the original exception.
    def committed_exc_app(environ, start_response):
        start_response("200 OK", [("Content-Type", "text/plain")])

        def gen():
            yield b"sent"
            try:
                raise ValueError("after commit")
            except ValueError:
                start_response("500 Internal Server Error", [], sys.exc_info())

        return gen()

    @middleware
    def passthrough(request, next_call):
        return next_call(request)

    _, err_text = _run_wsgiref(passthrough(committed_exc_app))
    assert "ValueError: after commit" in err_text


def test_wsgi_multiple_set_cookie_and_filtered_headers():
    c1 = "a=1; Expires=Wed, 21 Oct 2015 07:28:00 GMT; Path=/"
    c2 = "b=2; HttpOnly"

    @request_response
    def view(request: Request) -> Response:
        resp = PlainTextResponse("ok")
        resp.headers.append("Set-Cookie", c1)
        resp.headers.append("Set-Cookie", c2)
        return resp

    @middleware
    def add_cookie(request, next_call):
        resp = next_call(request)
        resp.headers.append("Set-Cookie", "mw=1")
        return resp

    _, headers, body = _run_wsgi(add_cookie(view))
    assert body == b"ok"
    assert [v for k, v in headers if k.lower() == "set-cookie"] == [c1, c2, "mw=1"]

    sse = SendEventResponse(
        iter([ServerSentEvent(data="hi")]),
        headers=Headers([("Set-Cookie", c1), ("Set-Cookie", c2)]),
    )
    _, sse_headers, _ = _run_wsgi(sse)
    assert [v for k, v in sse_headers if k.lower() == "set-cookie"] == [c1, c2]

    class FilteredHeaders(MutableHeaders):
        def items(self):
            return [(k, v) for k, v in super().items() if k != "x-secret"]

    resp = PlainTextResponse("ok")
    resp.headers = FilteredHeaders([("X-Secret", "hidden"), ("X-Public", "visible")])
    names = [k.lower() for k, _ in resp.list_headers(as_bytes=False)]
    assert "x-secret" not in names and "x-public" in names


def test_wsgi_stream_write():
    var: ContextVar[str] = ContextVar("sw_var", default="unset")
    produced = []
    closed_events = []

    def streaming_write_app(environ, start_response):
        assert var.get() == "from-caller"
        write = start_response(
            "200 OK",
            [
                ("Content-Type", "text/plain"),
                ("Set-Cookie", "a=1"),
                ("Set-Cookie", "b=2"),
            ],
        )
        try:
            for idx in range(3):
                produced.append(idx)
                write(f"chunk-{idx};".encode())
        finally:
            closed_events.append("finally")
        return []

    @middleware
    def tag(request, next_call):
        resp = next_call(request)
        resp.headers["X-Stream"] = "1"
        resp.headers.append("Set-Cookie", "mw=3")
        return resp

    token = var.set("from-caller")
    try:
        env = {}
        setup_testing_defaults(env)
        captured = []
        body_iter = tag(stream_write(streaming_write_app))(
            env,
            lambda s, h, e=None: (captured.append((s, list(h))) or (lambda _b: None)),
        )
        try:
            # Synchronous turn-taking backpressure: only chunk 0 produced on startup.
            assert produced == [0]
            assert next(body_iter) == b"chunk-0;"
            assert produced == [0]
            assert next(body_iter) == b"chunk-1;"
            assert produced == [0, 1]
            # Early close wakes blocked write() and runs finally deterministically.
        finally:
            body_iter.close()
    finally:
        var.reset(token)

    assert closed_events == ["finally"]
    assert [v for k, v in captured[-1][1] if k.lower() == "set-cookie"] == [
        "a=1",
        "b=2",
        "mw=3",
    ]

    # Real wsgiref exc_info post-commit bare `raise` does not leak internal call_start frame.
    def wsgiref_exc_app(environ, start_response):
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        write(b"first")
        try:
            raise RuntimeError("app boom")
        except RuntimeError:
            start_response("500 Internal Server Error", [], sys.exc_info())
        return []

    _, err_text = _run_wsgiref(stream_write(wsgiref_exc_app))
    assert "RuntimeError: app boom" in err_text
    assert "call_start" not in err_text

    # StopIteration raised inside app() is wrapped rather than treated as EOF.
    def stop_iter_app(environ, start_response):
        write = start_response("200 OK", [])
        write(b"ok")
        raise StopIteration("unexpected")

    with pytest.raises(RuntimeError, match="StopIteration"):
        _run_wsgi(stream_write(stop_iter_app))

    # Standalone leading empty chunk before start_response is forwarded.
    def leading_empty_app(environ, start_response):
        def gen():
            yield b""
            start_response("200 OK", [("Content-Type", "text/plain")])
            yield b"done"

        return gen()

    _, _, body = _run_wsgi(stream_write(leading_empty_app))
    assert body == b"done"

    # Finite close_timeout uses shallow dict(environ) with wsgi.multithread=True and unblocks.
    release = threading.Event()
    seen_env = {}

    def stuck_app(environ, start_response):
        seen_env["multithread"] = environ["wsgi.multithread"]
        environ["APP_KEY"] = "isolated"
        write = start_response("200 OK", [])
        write(b"hi")
        release.wait(timeout=2.0)
        return []

    outer_env = {"wsgi.multithread": False}
    setup_testing_defaults(outer_env)
    it = stream_write(stuck_app, close_timeout=0.05)(
        outer_env, lambda s, h, e=None: (lambda _b: None)
    )
    try:
        assert next(it) == b"hi"
        started = time.monotonic()
        it.close()
        assert time.monotonic() - started < 0.5
        assert seen_env["multithread"] is True
        assert "APP_KEY" not in outer_env
    finally:
        release.set()


@pytest.mark.parametrize("consume", [True, False], ids=["eof", "unstarted"])
def test_wsgi_stream_write_close_error(consume):
    class Delayed204:
        def __init__(self, sr):
            self._sr = sr

        def __iter__(self):
            self._sr("204 No Content", [])
            return iter(())

        def close(self):
            raise RuntimeError("close boom")

    env = {}
    setup_testing_defaults(env)
    it = stream_write(lambda e, sr: Delayed204(sr))(
        env, lambda s, h, e=None: (lambda _b: None)
    )
    with pytest.raises(RuntimeError, match="close boom"):
        if consume:
            list(it)
        else:
            it.close()
    it.close()
    assert list(it) == []


def test_wsgi_stream_write_gc_aborts_worker():
    worker = None
    cleaned = threading.Event()

    def app(environ, start_response):
        nonlocal worker
        worker = threading.current_thread()
        write = start_response("200 OK", [])
        try:
            write(b"first")
        finally:
            cleaned.set()
        return []

    it = stream_write(app)({}, lambda s, h, e=None: (lambda _b: None))
    iterator_ref = weakref.ref(it)
    del it
    gc.collect()
    assert iterator_ref() is None
    assert worker is not None
    worker.join(timeout=2)
    assert not worker.is_alive()
    assert cleaned.is_set()
