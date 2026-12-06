import json
import sys
import tempfile
import time
from http.client import parse_headers
from inspect import cleandoc
from io import BytesIO, StringIO
from pathlib import Path
from typing import Callable, Generator
from wsgiref.handlers import SimpleHandler
from wsgiref.util import setup_testing_defaults
from wsgiref.validate import validator

import httpx
import pytest

from baize.datastructures import Address, FormData, Headers, UploadFile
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
    NextRequest,
    NextResponse,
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
    request_response,
    stream_write,
)
from baize.wsgi.middleware import ensure_next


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


@middleware
def wsgi_passthrough(request, next_call):
    return next_call(request)


@pytest.fixture
def wsgi_exchange():
    environ = {"QUERY_STRING": "", "delete_me": "before"}
    setup_testing_defaults(environ)
    starts = []

    def start_response(status, headers, exc_info=None):
        starts.append((status, dict(headers)))
        return lambda data: pytest.fail(f"Unexpected outer write: {data!r}")

    return environ, start_response, starts


@pytest.fixture
def wsgi_server():
    environ = {"QUERY_STRING": ""}
    setup_testing_defaults(environ)
    output, errors = BytesIO(), StringIO()
    return SimpleHandler(BytesIO(), output, errors, environ), output, errors


@pytest.mark.parametrize(
    ("body_kind", "expected"),
    [
        ("list", [b"a", b"b"]),
        ("tuple", [b"a", b"b"]),
        ("generator", [b"a", b"b"]),
        ("empty_list", []),
        ("empty_generator", []),
        ("write", [b"write", b"a", b"b"]),
    ],
)
def test_middleware_wsgi_validator(wsgi_exchange, body_kind, expected):
    environ, start_response, starts = wsgi_exchange
    headers = [("Content-Type", "text/plain")]

    @middleware
    def mutate(request, next_call):
        request["added"] = "after"
        del request["delete_me"]
        return next_call(request)

    def app(inner_environ, start_response):
        assert type(inner_environ) is dict
        assert inner_environ is environ
        assert inner_environ.copy()["added"] == "after"
        assert "delete_me" not in inner_environ

        def deferred():
            start_response("200 OK", headers)
            if body_kind == "generator":
                yield b"a"
                yield b"b"

        if body_kind in {"generator", "empty_generator"}:
            return deferred()
        write = start_response("200 OK", headers)
        if body_kind == "write":
            write(b"write")
        if body_kind == "empty_list":
            return []
        if body_kind == "tuple":
            return (b"a", b"b")
        return [b"a", b"b"]

    result = validator(mutate(validator(app)))(environ, start_response)
    try:
        assert list(result) == expected
        assert starts == [("200 OK", {"content-type": "text/plain"})]
    finally:
        result.close()


@pytest.mark.parametrize("deferred", [False, True])
def test_middleware_write_interleaves_with_body(wsgi_exchange, deferred):
    def app(environ, start_response):
        def generate():
            if deferred:
                write = start_response("200 OK", [])
                write(b"before")
            else:
                write = eager_write
            write(b"first")
            yield b"chunk-1"
            write(b"between")
            yield b"chunk-2"
            write(b"after")

        if not deferred:
            eager_write = start_response("200 OK", [])
            eager_write(b"before")
        return generate()

    environ, start_response, _ = wsgi_exchange
    assert list(wsgi_passthrough(app)(environ, start_response)) == [
        b"before",
        b"first",
        b"chunk-1",
        b"between",
        b"chunk-2",
        b"after",
    ]


@pytest.mark.parametrize(
    "commit",
    [
        "replace",
        "write",
        "outer_start",
        "empty_yield",
        "yield",
        "replaced_prefix",
        "iterate",
        "iterable",
    ],
)
def test_middleware_start_response_exc_info(wsgi_exchange, commit):
    error = ValueError("original error")

    def app(environ, start_response):
        write = start_response("200 OK", [("X-Original", "true")])

        def recover():
            try:
                raise error
            except ValueError:
                start_response(
                    "500 Internal Server Error", [("X-Error", "true")], sys.exc_info()
                )

        def generate():
            if commit == "empty_yield":
                yield b""
            elif commit == "yield":
                yield b"prefix"
            recover()
            yield b"error body"

        if commit == "replace":
            recover()
            return [b"error body"]
        if commit == "write":
            write(b"")
            recover()
        return generate()

    environ, start_response, starts = wsgi_exchange
    initial = ("200 OK", {"x-original": "true"})
    replacement = ("500 Internal Server Error", {"x-error": "true"})
    if commit == "replace":
        assert list(wsgi_passthrough(app)(environ, start_response)) == [b"error body"]
        assert starts == [replacement]
    elif commit in {"outer_start", "empty_yield"}:
        result = wsgi_passthrough(app)(environ, start_response)
        assert starts == [initial]
        expected = [b"", b"error body"] if commit == "empty_yield" else [b"error body"]
        assert list(result) == expected
        assert starts == [initial, replacement]
    else:

        @middleware
        def prefix(request, next_call):
            response = next_call(request)
            original = response.iterable

            def generate():
                yield b"prefix"
                yield from original

            response.iterable = generate()
            return response

        with pytest.raises(ValueError) as raised:
            if commit in {"iterate", "iterable"}:
                response = NextResponse.from_app(
                    app, NextRequest(environ, start_response)
                )
                if commit == "iterate":
                    next(response.render_stream())
                else:
                    next(iter(response.iterable))
            else:
                wrap = prefix if commit == "replaced_prefix" else wsgi_passthrough
                result = iter(wrap(app)(environ, start_response))
                assert starts == [initial]
                assert next(result) == b"prefix"
                next(result)
        assert raised.value is error


@pytest.mark.parametrize("layers", [1, 2])
def test_wsgi_middleware_replaces_headers_and_orders_writes(wsgi_server, layers):
    responses = []

    def app(environ, start_response):
        start_response(
            "200 OK",
            [
                ("Content-Type", "text/plain"),
                ("X-Original", "true"),
                ("X-Frame-Options", "DENY"),
                ("Vary", "Accept-Encoding"),
                ("X-Default", "app"),
                ("X-Override", "original"),
                ("X-Secret", "original"),
                ("X-Private", "original"),
            ],
        )

        def generate():
            try:
                raise ValueError("recoverable")
            except ValueError:
                start_response(
                    "503 Service Unavailable",
                    [("Content-Type", "text/plain"), ("X-Interim", "true")],
                    sys.exc_info(),
                )
                write = start_response(
                    "500 Internal Server Error",
                    [
                        ("Content-Type", "text/plain"),
                        ("X-Error", "true"),
                        ("X-Frame-Options", "SAMEORIGIN"),
                        ("X-Internal", "secret"),
                        ("Vary", "Cookie"),
                        ("X-Override", "error"),
                        ("X-Secret", "error"),
                        ("X-Private", "error"),
                    ],
                    sys.exc_info(),
                )
            write(b"first;")
            yield b"second;"
            write(b"third;")
            yield b"fourth;"
            write(b"fifth")

        return generate()

    @middleware
    def secure(request, next_call):
        response = next_call(request)
        responses.append(response)
        response.headers["X-Frame-Options"] = "DENY"
        assert response.headers.pop("X-Internal", None) is None
        response.headers.append("Vary", "Origin")
        assert response.headers.setdefault("X-Default", "mw") == "app"
        response.headers["X-Override"] = "inner"
        del response.headers["X-Secret"]
        response.set_cookie("inner", "preserved")
        return response

    @middleware
    def outer(request, next_call):
        response = next_call(request)
        responses.append(response)
        response.headers["X-Override"] = "outer"
        del response.headers["X-Private"]
        response.set_cookie("outer", "preserved")
        return response

    wrapped = secure(validator(app))
    if layers == 2:
        wrapped = outer(wrapped)
    handler, output, errors = wsgi_server
    handler.run(validator(wrapped))

    assert errors.getvalue() == ""
    head, body = output.getvalue().split(b"\r\n\r\n", 1)
    status, raw_headers = head.split(b"\r\n", 1)
    assert status == b"HTTP/1.0 500 Internal Server Error"
    headers = parse_headers(BytesIO(raw_headers + b"\r\n\r\n"))
    assert headers["x-frame-options"] == "DENY"
    assert "x-internal" not in headers
    assert headers["vary"] == "Cookie, Origin"
    assert headers["x-default"] == "mw"
    assert headers["x-override"] == ("outer" if layers == 2 else "inner")
    assert headers["x-error"] == "true"
    assert "x-interim" not in headers
    assert "x-original" not in headers
    assert "x-secret" not in headers
    if layers == 2:
        assert "x-private" not in headers
    cookies = [value.split(";", 1)[0] for value in headers.get_all("Set-Cookie")]
    assert cookies == (
        ["inner=preserved", "outer=preserved"] if layers == 2 else ["inner=preserved"]
    )
    assert body == b"first;second;third;fourth;fifth"
    assert [response.status_code for response in responses] == [500] * layers


@pytest.mark.parametrize("commit", ["write", "yield", "empty_yield"])
def test_wsgi_middleware_reraises_exc_info_after_commit(wsgi_server, commit):
    error = ValueError("original error")

    def app(environ, start_response):
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        if commit == "write":
            write(b"")
            yield b""
        elif commit == "yield":
            yield b"prefix"
        else:
            yield b""
        try:
            raise error
        except ValueError:
            start_response(
                "500 Internal Server Error",
                [("Content-Type", "text/plain")],
                sys.exc_info(),
            )

    responses = []

    @middleware
    def capture(request, next_call):
        response = next_call(request)
        responses.append(response)
        return response

    handler, output, _ = wsgi_server
    handler.setup_environ()
    handler.result = validator(capture(validator(app)))(
        handler.environ, handler.start_response
    )
    with pytest.raises(ValueError) as raised:
        handler.finish_response()
    if commit == "empty_yield" and sys.version_info < (3, 11):
        # CPython <3.11 wsgiref re-raises exc_info[0](exc_info[1]) after commit.
        assert raised.value.args == (error,)
    else:
        assert raised.value is error
    assert handler.headers_sent
    assert responses[0].status_code == 200
    assert output.getvalue().startswith(b"HTTP/1.0 200 OK\r\n")
    if commit == "yield":
        assert output.getvalue().endswith(b"\r\n\r\nprefix")


def test_middleware_duplicate_start_response(wsgi_exchange):
    def app(environ, start_response):
        start_response("200 OK", [])
        start_response("200 OK", [])
        return []

    environ, start_response, _ = wsgi_exchange
    with pytest.raises(AssertionError, match="Response already started"):
        wsgi_passthrough(app)(environ, start_response)


@pytest.mark.parametrize("retry", [False, True])
def test_wsgi_middleware_invalid_start_response_status(wsgi_exchange, retry):
    environ, start_response, starts = wsgi_exchange

    def app(environ, start_response):
        with pytest.raises(ValueError):
            start_response("invalid", [])
        if retry:
            start_response("200 OK", [("X-Retry", "yes")])
            yield b"retried"

    if retry:
        assert list(wsgi_passthrough(app)(environ, start_response)) == [b"retried"]
        assert starts == [("200 OK", {"x-retry": "yes"})]
    else:
        with pytest.raises(RuntimeError, match="without calling 'start_response'"):
            wsgi_passthrough(app)(environ, start_response)
        assert starts == []


def test_stacked_wsgi_middleware(wsgi_exchange):
    events = []
    produced = []

    def layer(app, label):
        @middleware
        def record(request, next_call):
            events.append(f"enter {label}")
            response = next_call(request)
            response.headers[f"x-{label}"] = label
            events.append(f"exit {label}")
            return response

        return record(app)

    def app(environ, start_response):
        events.append("app call")
        start_response("200 OK", [("x-app", "app")])

        def generate():
            for chunk in [b"a", b"b", b"c"]:
                produced.append(chunk)
                yield chunk

        return generate()

    environ, start_response, starts = wsgi_exchange
    result = layer(layer(layer(app, "inner"), "middle"), "outer")(
        environ, start_response
    )
    assert events == [
        "enter outer",
        "enter middle",
        "enter inner",
        "app call",
        "exit inner",
        "exit middle",
        "exit outer",
    ]
    assert starts == [
        (
            "200 OK",
            {
                "x-app": "app",
                "x-inner": "inner",
                "x-middle": "middle",
                "x-outer": "outer",
            },
        )
    ]
    stream = iter(result)
    assert produced == []
    expected = []
    for chunk in [b"a", b"b", b"c"]:
        assert next(stream) == chunk
        expected.append(chunk)
        assert produced == expected
    with pytest.raises(StopIteration):
        next(stream)


class CloseableWSGIBody:
    def __init__(self, *, fail=False):
        self.fail = fail
        self.events = []

    def __iter__(self):
        self.events.append("iter")
        return self.Stream(self)

    class Stream:
        def __init__(self, body):
            self.body = body
            self.chunks = body.chunks()

        def __iter__(self):
            return self

        def __next__(self):
            return next(self.chunks)

        def close(self):
            self.body.events.append("iterator closed")
            self.chunks.close()

    def chunks(self):
        yield b"a"
        if self.fail:
            raise ValueError("body failed")
        yield b"b"

    def close(self):
        self.events.append("iterable closed")


@pytest.mark.parametrize("wrap", ["direct", "render_stream", "iterable"])
@pytest.mark.parametrize("consume", ["all", "early_close", "unstarted_close"])
def test_wsgi_middleware_stream_cleanup(wsgi_exchange, wrap, consume):
    body = CloseableWSGIBody()

    def app(environ, start_response):
        start_response("200 OK", [])
        return body

    @middleware
    def stream(request, next_call):
        response = next_call(request)
        if wrap == "direct":
            return response
        iterable = (
            response.render_stream() if wrap == "render_stream" else response.iterable
        )
        return StreamResponse(iterable)

    environ, start_response, _ = wsgi_exchange
    result = stream(app)(environ, start_response)
    assert body.events == []
    if consume == "all":
        assert list(result) == [b"a", b"b"]
    elif consume == "early_close":
        assert next(iter(result)) == b"a"
    result.close()
    result.close()
    expected_events = (
        ["iterable closed"]
        if consume == "unstarted_close"
        else ["iter", "iterator closed", "iterable closed"]
    )
    assert body.events == expected_events


@pytest.mark.parametrize(
    "outcome", ["replace", "handler_error", "response_error", "body_error"]
)
def test_wsgi_middleware_closes_all_next_responses(wsgi_exchange, outcome):
    bodies = []

    def app(environ, start_response):
        start_response("200 OK", [])
        body = CloseableWSGIBody(fail=outcome == "body_error")
        bodies.append(body)
        return body

    class BrokenResponse(Response):
        def __call__(self, environ, start_response):
            raise ValueError("response failed")

    @middleware
    def replace(request, next_call):
        next_call(request)
        response = next_call(request)
        if outcome == "handler_error":
            raise ValueError("handler failed")
        if outcome == "response_error":
            return BrokenResponse()
        if outcome == "body_error":
            return response
        return PlainTextResponse("replacement")

    environ, start_response, _ = wsgi_exchange
    if outcome == "replace":
        result = replace(app)(environ, start_response)
        assert all(body.events == [] for body in bodies)
        assert list(result) == [b"replacement"]
    else:
        with pytest.raises(ValueError, match=f"{outcome.partition('_')[0]} failed"):
            list(replace(app)(environ, start_response))
    assert len(bodies) == 2
    if outcome == "body_error":
        assert bodies[0].events == ["iterable closed"]
        assert bodies[1].events == ["iter", "iterator closed", "iterable closed"]
    else:
        assert all(body.events == ["iterable closed"] for body in bodies)


@pytest.mark.parametrize("mode", ["error", "nonempty", "infinite", "empty", "blanks"])
def test_wsgi_middleware_deferred_start_failure_closes_body(wsgi_exchange, mode):
    error = ValueError("body failed before the first yield")
    yielded = []

    class DeferredBody(CloseableWSGIBody):
        def chunks(self):
            if mode == "error":
                raise error
            if mode == "nonempty":
                yield b"unexpected"
            elif mode == "infinite":
                while True:
                    assert not yielded, "middleware requested another invalid chunk"
                    yielded.append(b"unexpected")
                    yield yielded[-1]
            elif mode == "blanks":
                yield b""
                yield b""

    body = DeferredBody()

    def app(environ, start_response):
        return body

    environ, start_response, starts = wsgi_exchange
    if mode == "error":
        with pytest.raises(ValueError) as raised:
            wsgi_passthrough(app)(environ, start_response)
        assert raised.value is error
    else:
        match = (
            "yielded a non-empty chunk before calling 'start_response'"
            if mode in {"nonempty", "infinite"}
            else "without calling 'start_response'"
        )
        with pytest.raises(RuntimeError, match=match):
            wsgi_passthrough(app)(environ, start_response)
    if mode == "infinite":
        assert yielded == [b"unexpected"]
    assert starts == []
    assert body.events == ["iter", "iterator closed", "iterable closed"]


def test_wsgi_middleware_ignores_empty_chunks_before_start_response(wsgi_exchange):
    def app(environ, start_response):
        yield b""
        yield b""
        start_response("200 OK", [("Content-Type", "text/plain")])
        yield b"ok"

    environ, start_response, starts = wsgi_exchange
    result = wsgi_passthrough(app)(environ, start_response)
    assert starts == [("200 OK", {"content-type": "text/plain"})]
    assert list(result) == [b"ok"]


class TrackedWSGIBody(CloseableWSGIBody):
    def __init__(self, name, closed):
        super().__init__()
        self.name = name
        self.closed = closed

    def close(self):
        super().close()
        self.closed.append(self.name)


@pytest.mark.parametrize("replacement_kind", ["list", "tracked", "wrapper"])
@pytest.mark.parametrize("consume", ["all", "early_close", "unstarted_close"])
def test_wsgi_middleware_closes_replaced_iterables(
    wsgi_exchange, replacement_kind, consume
):
    closed = []
    wrapper_exits = []
    original = TrackedWSGIBody("original", closed)

    def app(environ, start_response):
        start_response("200 OK", [])
        return original

    @middleware
    def replace(request, next_call):
        response = next_call(request)
        source = response.iterable

        class Wrapper(TrackedWSGIBody):
            def chunks(self):
                try:
                    for chunk in source:
                        yield chunk.upper()
                finally:
                    wrapper_exits.append(True)

        if replacement_kind == "list":
            response.iterable = [b"x", b"y"]
        elif replacement_kind == "tracked":
            response.iterable = TrackedWSGIBody("replacement", closed)
        else:
            response.iterable = Wrapper("replacement", closed)
        return response

    environ, start_response, _ = wsgi_exchange
    result = replace(app)(environ, start_response)
    assert closed == []
    expected = {"list": [b"x", b"y"], "tracked": [b"a", b"b"], "wrapper": [b"A", b"B"]}
    if consume == "all":
        assert list(result) == expected[replacement_kind]
    elif consume == "early_close":
        assert next(iter(result)) == expected[replacement_kind][0]
    result.close()
    result.close()

    # A wrapper may exhaust the original before response cleanup begins.
    if replacement_kind == "list":
        assert closed == ["original"]
    elif replacement_kind == "wrapper" and consume == "all":
        assert closed == ["original", "replacement"]
    else:
        assert closed == ["replacement", "original"]
    assert original.events.count("iterable closed") == 1
    assert wrapper_exits == (
        [True] if replacement_kind == "wrapper" and consume != "unstarted_close" else []
    )


def test_wsgi_middleware_start_response_failure_closes_replaced_iterables(
    wsgi_exchange,
):
    closed = []
    bodies = iter([TrackedWSGIBody(name, closed) for name in ("earlier", "original")])
    replacement = TrackedWSGIBody("replacement", closed)
    error = ValueError("server rejected response headers")

    def app(environ, start_response):
        start_response("200 OK", [])
        return next(bodies)

    @middleware
    def replace(request, next_call):
        next_call(request)
        response = next_call(request)
        response.iterable = replacement
        return response

    def reject(status, headers, exc_info=None):
        assert status == "200 OK"
        raise error

    environ, _, _ = wsgi_exchange
    with pytest.raises(ValueError) as raised:
        replace(app)(environ, reject)
    assert raised.value is error
    assert closed == ["replacement", "original", "earlier"]
    assert replacement.events == ["iterable closed"]


def test_wsgi_next_response_closes_shared_iterator_once():
    closed = []
    body = CloseableWSGIBody()
    original = iter(body)
    close_original = original.close

    def track_original_close():
        closed.append("original")
        close_original()

    original.close = track_original_close
    response = NextResponse(original)

    class Replacement:
        def __iter__(self):
            return original

        def close(self):
            closed.append("replacement")

    response.iterable = Replacement()
    assert list(response.render_stream()) == [b"a", b"b"]
    response.close()
    assert body.events == ["iter", "iterator closed"]
    assert closed == ["original", "replacement"]


def test_wsgi_next_response_reentrant_render_keeps_active_iterator():
    body = CloseableWSGIBody()
    response = NextResponse(body)
    stream = response.render_stream()
    try:
        assert next(stream) == b"a"
        assert list(response.render_stream()) == []
        assert list(stream) == [b"b"]
    finally:
        stream.close()
    assert body.events == ["iter", "iterator closed", "iterable closed"]


def test_wsgi_next_response_close_stops_active_stream():
    response = NextResponse([b"a", b"b"])
    stream = response.render_stream()
    assert next(stream) == b"a"
    response.close()
    assert list(stream) == []


@pytest.mark.parametrize("error_type", [KeyboardInterrupt, SystemExit])
@pytest.mark.parametrize("stage", ["iter", "next", "call", "from_app", "middleware"])
def test_wsgi_middleware_propagates_fatal_cleanup_errors(
    wsgi_exchange, error_type, stage
):
    environ, start_response, _ = wsgi_exchange
    error = error_type("cleanup failed")
    closes = []

    class Body:
        def __iter__(self):
            if stage == "iter":
                raise ValueError("iterator creation failed")
            return self

        def __next__(self):
            if stage == "from_app":
                return b"invalid chunk before start_response"
            raise ValueError("iteration failed")

        def close(self):
            closes.append(True)
            raise error

    def app(environ, start_response):
        if stage != "from_app":
            start_response("200 OK", [])
        return Body()

    def reject(status, headers, exc_info=None):
        raise ValueError("response start failed")

    @middleware
    def fail(request, next_call):
        next_call(request)
        raise ValueError("middleware handler failed")

    with pytest.raises(error_type) as raised:
        if stage in {"iter", "next"}:
            ensure_next(Body())
        elif stage == "call":
            NextResponse(Body())(environ, reject)
        elif stage == "from_app":
            NextResponse.from_app(app, NextRequest(environ, start_response))
        else:
            fail(app)(environ, start_response)
    assert raised.value is error
    assert closes == [True]


def test_wsgi_ensure_next():
    assert list(ensure_next([b"a", b"b"])) == [b"a", b"b"]
    assert list(ensure_next([])) == []
    body = CloseableWSGIBody()
    result = ensure_next(body)
    result.close()
    result.close()
    assert list(result) == []
    assert body.events == ["iter", "iterator closed", "iterable closed"]


def test_wsgi_multiple_set_cookie_and_exc_info_replay():
    c1 = "a=1; Expires=Wed, 21 Oct 2015 07:28:00 GMT; Path=/"
    c2 = "b=2; Expires=Thu, 22 Oct 2015 07:28:00 GMT; HttpOnly"

    def run_wsgi(app):
        environ = {}
        setup_testing_defaults(environ)
        captured = []

        def start_response(status, headers, exc_info=None):
            captured.append((status, list(headers)))
            return lambda _data: None

        body_iter = app(environ, start_response)
        try:
            body = b"".join(body_iter)
        finally:
            if hasattr(body_iter, "close"):
                body_iter.close()
        return captured[-1][0], captured[-1][1], body

    @request_response
    def view(request: Request) -> Response:
        resp = PlainTextResponse("ok")
        resp.headers.append("Set-Cookie", c1)
        resp.headers.append("Set-Cookie", c2)
        resp.set_cookie("c", "3", path="/")
        return resp

    @middleware
    def add_cookie(request, next_call):
        resp = next_call(request)
        resp.headers.append("Set-Cookie", "mw=1; Path=/")
        resp.set_cookie("mw2", "2", path="/")
        return resp

    @middleware
    def passthrough(request, next_call):
        return next_call(request)

    _, headers, body = run_wsgi(passthrough(add_cookie(view)))
    assert body == b"ok"
    assert [v for k, v in headers if k.lower() == "set-cookie"] == [
        c1,
        c2,
        "c=3; path=/; samesite=lax",
        "mw=1; Path=/",
        "mw2=2; path=/; samesite=lax",
    ]

    # SendEventResponse preserves multi-value Headers passed to __init__.
    def sse_gen():
        yield ServerSentEvent(data="ok")

    sse = SendEventResponse(
        sse_gen(), headers=Headers([("Set-Cookie", c1), ("Set-Cookie", c2)])
    )
    _, sse_headers, _ = run_wsgi(sse)
    assert [v for k, v in sse_headers if k.lower() == "set-cookie"] == [c1, c2]

    # exc_info header replacement replays tracked multi-value Set-Cookie edits.
    def exc_app(environ, start_response):
        start_response("200 OK", [("Set-Cookie", "old=0")])

        def gen():
            try:
                raise RuntimeError("replace")
            except RuntimeError:
                start_response(
                    "500 Internal Server Error",
                    [("Set-Cookie", c1), ("Set-Cookie", c2)],
                    sys.exc_info(),
                )
                yield b"recovered"

        return gen()

    @middleware
    def mw_append(request, next_call):
        resp = next_call(request)
        resp.headers.append("Set-Cookie", "after=1")
        return resp

    status, replay_headers, replay_body = run_wsgi(mw_append(exc_app))
    assert status.startswith("500")
    assert replay_body == b"recovered"
    assert [v for k, v in replay_headers if k.lower() == "set-cookie"] == [
        c1,
        c2,
        "after=1",
    ]


def test_wsgi_default_middleware_thread_affinity_and_transform_safety():
    import sqlite3
    import threading
    from contextvars import ContextVar

    local = threading.local()
    var: ContextVar[str] = ContextVar("wsgi_var", default="unset")

    @middleware
    def passthrough(request, next_call):
        return next_call(request)

    # 1. Same-thread execution preserves threading.local, sqlite3 affinity, and ContextVar write-back.
    def affine_app(environ, start_response):
        assert threading.get_ident() == local.tid
        row = local.conn.execute("SELECT 42").fetchone()
        assert row == (42,)
        var.set("updated-in-app")
        start_response("200 OK", [("Content-Type", "text/plain")])
        return [b"affine-ok"]

    conn = sqlite3.connect(":memory:", check_same_thread=True)
    try:
        local.tid = threading.get_ident()
        local.conn = conn
        token = var.set("initial")
        try:
            environ = {}
            setup_testing_defaults(environ)
            body = b"".join(
                passthrough(passthrough(affine_app))(
                    environ, lambda _s, _h, _e=None: lambda _b: None
                )
            )
            assert body == b"affine-ok"
            assert var.get() == "updated-in-app"
        finally:
            var.reset(token)
    finally:
        conn.close()

    # 2. Third-party transforming middleware above baize @middleware must not be bypassed by write().
    def third_party_upper(app):
        def wrapper(environ, start_response):
            captured = []

            def sr(status, headers, exc_info=None):
                outer_write = start_response(status, headers, exc_info)

                def upper_write(data):
                    outer_write(data.upper())

                captured.append(upper_write)
                return upper_write

            result = app(environ, sr)
            try:
                for chunk in result:
                    yield chunk.upper()
            finally:
                if hasattr(result, "close"):
                    result.close()

        return wrapper

    def gen_write_app(environ, start_response):
        write = start_response("200 OK", [("Content-Type", "text/plain")])

        def gen():
            write(b"w1-")
            yield b"y1-"
            write(b"w2-")
            yield b"y2"

        return gen()

    environ = {}
    setup_testing_defaults(environ)
    written = []

    def server_start(status, headers, exc_info=None):
        return written.append

    yielded = list(third_party_upper(passthrough(gen_write_app))(environ, server_start))
    assert b"".join(written) + b"".join(yielded) == b"W1-Y1-W2-Y2"


def test_wsgi_stream_write_incremental_tcp_backpressure_errors_and_close():
    import socket
    import threading
    from contextvars import ContextVar
    from wsgiref.simple_server import WSGIRequestHandler, make_server

    class SilentHandler(WSGIRequestHandler):
        def log_message(self, format, *args):
            pass

    @middleware
    def add_cookie_and_upper(request, next_call):
        resp = next_call(request)
        resp.headers.append("Set-Cookie", "mw=1; Path=/")
        orig = resp.iterable

        def upper():
            try:
                for chunk in orig:
                    yield chunk.upper()
            finally:
                if hasattr(orig, "close"):
                    orig.close()

        resp.iterable = upper()
        return resp

    @middleware
    def passthrough(request, next_call):
        return next_call(request)

    # 1. Real TCP incremental delivery + ordering + multi-Set-Cookie + wsgiref.validate.
    release_second = threading.Event()
    c1 = "a=1; Expires=Wed, 21 Oct 2015 07:28:00 GMT; Path=/"
    c2 = "b=2; Path=/; HttpOnly"

    def imperative_app(environ, start_response):
        write = start_response(
            "200 OK",
            [("Content-Type", "text/plain"), ("Set-Cookie", c1), ("Set-Cookie", c2)],
        )
        write(b"first-")
        assert release_second.wait(timeout=5)
        write(b"second-")
        return [b"tail"]

    wrapped = validator(passthrough(add_cookie_and_upper(stream_write(imperative_app))))
    server = make_server("127.0.0.1", 0, wrapped, handler_class=SilentHandler)
    port = server.server_port
    server_thread = threading.Thread(target=server.handle_request, daemon=True)
    server_thread.start()
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=5) as sock:
            sock.sendall(
                f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nConnection: close\r\n\r\n".encode()
            )
            received = bytearray()
            while b"FIRST-" not in received:
                part = sock.recv(4096)
                assert part, "Socket closed before first incremental chunk arrived"
                received.extend(part)
            # Chunk 1 arrived over TCP BEFORE chunk 2 was released!
            assert b"SECOND-" not in received
            release_second.set()
            while True:
                part = sock.recv(4096)
                if not part:
                    break
                received.extend(part)
        raw = bytes(received)
        header_block, _, body = raw.partition(b"\r\n\r\n")
        assert body == b"FIRST-SECOND-TAIL"
        header_lines = header_block.decode("latin-1").split("\r\n")[1:]
        cookies = [
            line.split(": ", 1)[1]
            for line in header_lines
            if line.lower().startswith("set-cookie:")
        ]
        assert cookies == [c1, c2, "mw=1; Path=/"]
    finally:
        release_second.set()
        server_thread.join(timeout=5)
        server.server_close()

    # 1b. Real TCP client early disconnect closes stream_write iterable, wakes blocked
    #     write(), runs finally cleanup, and joins the worker thread.
    tcp_cleanup = threading.Event()
    before_tcp_threads = {t.ident for t in threading.enumerate()}

    def tcp_infinite_write_app(environ, start_response):
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        try:
            write(b"first-chunk\n")
            while True:
                write(b"x" * 65536)
        finally:
            tcp_cleanup.set()

    close_server = make_server(
        "127.0.0.1",
        0,
        passthrough(stream_write(tcp_infinite_write_app, close_timeout=2.0)),
        handler_class=SilentHandler,
    )
    close_server.handle_error = lambda *_args: None
    close_port = close_server.server_port
    close_thread = threading.Thread(target=close_server.handle_request, daemon=True)
    close_thread.start()
    try:
        with socket.create_connection(("127.0.0.1", close_port), timeout=5) as sock:
            sock.sendall(
                f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{close_port}\r\nConnection: close\r\n\r\n".encode()
            )
            seen = bytearray()
            while b"first-chunk\n" not in seen:
                part = sock.recv(4096)
                assert part
                seen.extend(part)
        # Socket closed mid-stream -> wsgiref hits broken pipe & closes response iterable.
        assert tcp_cleanup.wait(timeout=5)
        close_thread.join(timeout=5)
        assert not close_thread.is_alive()
        leaked = [
            t
            for t in threading.enumerate()
            if t.ident not in before_tcp_threads and t.name == "baize-stream-write"
        ]
        assert leaked == []
    finally:
        close_server.server_close()

    # 2. Strict synchronous write() handoff (0-ahead backpressure, zero concurrent environ
    #    access across start_response/middleware/chunks) + ContextVar propagation.
    ctx_var: ContextVar[str] = ContextVar("sw_ctx", default="unset")
    worker_steps = []
    close_ctx = []

    def bp_app(environ, start_response):
        app_val = ctx_var.get()
        environ["STEP"] = "before-write-1"
        write = start_response("200 OK", [("X-Ctx", app_val)])
        write(b"1:")
        worker_steps.append(("after-write-1", environ["STEP"]))
        environ["STEP"] = "after-write-1"
        write(b"2:")
        worker_steps.append(("after-write-2", environ["STEP"]))
        environ["STEP"] = "after-write-2"

        def gen():
            try:
                worker_steps.append(("in-gen", environ["STEP"]))
                environ["STEP"] = "in-gen"
                yield ctx_var.get().encode()
            finally:
                close_ctx.append(ctx_var.get())

        return gen()

    @middleware
    def check_environ_mw(request, next_call):
        resp = next_call(request)
        time.sleep(0.03)
        assert request._environ["STEP"] == "before-write-1"
        request._environ["STEP"] = "in-middleware"
        return resp

    token = ctx_var.set("propagated")
    try:
        environ = {}
        setup_testing_defaults(environ)
        environ["wsgi.multithread"] = False

        def slow_sr(status, headers, exc_info=None):
            time.sleep(0.03)
            assert environ["STEP"] == "in-middleware"
            environ["STEP"] = "in-start-response"
            return lambda _b: None

        it = iter(check_environ_mw(stream_write(bp_app))(environ, slow_sr))
        try:
            # Worker is strictly paused inside write(b"1:") during middleware, start_response,
            # and after pulling chunk 1.
            time.sleep(0.03)
            assert worker_steps == []
            assert next(it) == b"1:"
            time.sleep(0.03)
            assert worker_steps == []
            assert environ["STEP"] == "in-start-response"
            environ["STEP"] = "after-chunk-1"

            assert next(it) == b"2:"
            time.sleep(0.03)
            assert worker_steps == [("after-write-1", "after-chunk-1")]
            assert environ["STEP"] == "after-write-1"
            environ["STEP"] = "after-chunk-2"

            assert next(it) == b"propagated"
            assert worker_steps == [
                ("after-write-1", "after-chunk-1"),
                ("after-write-2", "after-chunk-2"),
                ("in-gen", "after-write-2"),
            ]
            assert environ["STEP"] == "in-gen"
            with pytest.raises(StopIteration):
                next(it)
        finally:
            it.close()
    finally:
        ctx_var.reset(token)
    assert close_ctx == ["propagated"]

    # 2b. Interleaved write() + yield inside generator, delayed start_response+write+yield,
    #     and start_response rejection after write(b"1") never advancing past write(b"1").
    def interleaved_app(environ, start_response):
        write = start_response("200 OK", [])

        def gen():
            write(b"w1-")
            yield b"y1-"
            write(b"w2-")
            yield b"y2"

        return gen()

    environ = {}
    setup_testing_defaults(environ)
    assert (
        b"".join(
            passthrough(stream_write(interleaved_app))(
                environ, lambda _s, _h, _e=None: None
            )
        )
        == b"w1-y1-w2-y2"
    )

    def delayed_write_and_yield(environ, start_response):
        def gen():
            yield b""
            write = start_response("200 OK", [("X-Delayed", "1")])
            write(b"dw-")
            yield b"dy"

        return gen()

    assert (
        b"".join(
            stream_write(delayed_write_and_yield)(environ, lambda _s, _h, _e=None: None)
        )
        == b"dw-dy"
    )

    advanced_after_reject = False
    reject_cleaned = threading.Event()

    def reject_write_app(environ, start_response):
        nonlocal advanced_after_reject
        try:
            write = start_response("200 OK", [])
            write(b"first")
            advanced_after_reject = True
            return []
        finally:
            reject_cleaned.set()

    def rejecting_sr(status, headers, exc_info=None):
        time.sleep(0.03)
        raise ValueError("rejected headers")

    with pytest.raises(ValueError, match="rejected headers"):
        stream_write(reject_write_app)(environ, rejecting_sr)
    assert reject_cleaned.wait(timeout=2)
    assert advanced_after_reject is False

    # 3. Delayed start_response (with empty b"" yields, and start_response+write then StopIteration).
    def delayed_write_only(environ, start_response):
        def gen():
            yield b""
            write = start_response("200 OK", [("X-Delayed", "1")])
            write(b"only-written")
            return
            yield b""  # pragma: no cover

        return gen()

    environ = {}
    setup_testing_defaults(environ)
    seen_headers = []
    body = b"".join(
        stream_write(delayed_write_only)(
            environ, lambda s, h, _e=None: seen_headers.append((s, list(h)))
        )
    )
    assert seen_headers == [("200 OK", [("X-Delayed", "1")])]
    assert body == b"only-written"

    # 4. Pre-start error, post-start error, and server-thread exc_info replacement.
    def pre_error_app(environ, start_response):
        raise ValueError("before start")

    environ = {}
    setup_testing_defaults(environ)
    with pytest.raises(ValueError, match="before start"):
        stream_write(pre_error_app)(environ, lambda _s, _h, _e=None: None)

    def post_error_app(environ, start_response):
        write = start_response("200 OK", [])
        write(b"ok")
        raise RuntimeError("after start")

    it = iter(stream_write(post_error_app)(environ, lambda _s, _h, _e=None: None))
    assert next(it) == b"ok"
    with pytest.raises(RuntimeError, match="after start"):
        next(it)

    caller_tid = threading.get_ident()
    exc_start_tids = []

    def exc_replace_app(environ, start_response):
        start_response("200 OK", [("X-Stage", "init")])

        def gen():
            try:
                raise KeyError("boom")
            except KeyError:
                start_response(
                    "500 Internal Server Error",
                    [("X-Stage", "replaced")],
                    sys.exc_info(),
                )
                yield b"fixed"

        return gen()

    def recording_sr(status, headers, exc_info=None):
        exc_start_tids.append((threading.get_ident(), status, list(headers)))
        return lambda _b: None

    body = b"".join(passthrough(stream_write(exc_replace_app))(environ, recording_sr))
    assert body == b"fixed"
    assert exc_start_tids[-1][0] == caller_tid
    assert exc_start_tids[-1][1].startswith("500")
    assert ("x-stage", "replaced") in [(k.lower(), v) for k, v in exc_start_tids[-1][2]]

    # 5. Early close() stops infinite write() app cleanly and joins worker thread.
    cleanup_ran = threading.Event()

    def infinite_write_app(environ, start_response):
        write = start_response("200 OK", [])
        try:
            i = 0
            while True:
                write(f"{i}-".encode())
                i += 1
        finally:
            cleanup_ran.set()

    before_threads = {t.ident for t in threading.enumerate()}
    it = iter(
        passthrough(stream_write(infinite_write_app, close_timeout=2.0))(
            environ, lambda _s, _h, _e=None: None
        )
    )
    assert next(it) == b"0-"
    it.close()
    assert cleanup_ran.wait(timeout=2)
    # Worker thread was joined before close() returned.
    new_sw_threads = [
        t
        for t in threading.enumerate()
        if t.ident not in before_threads and t.name == "baize-stream-write"
    ]
    assert new_sw_threads == []

    # 6. Bounded close_timeout returns promptly if worker is blocked outside write().
    unblock_worker = threading.Event()
    worker_exited = threading.Event()

    def blocked_io_app(environ, start_response):
        write = start_response("200 OK", [])
        try:
            write(b"initial")
            write(b"never")
        finally:
            try:
                unblock_worker.wait(timeout=5)
            finally:
                worker_exited.set()
        return []

    it = iter(
        stream_write(blocked_io_app, close_timeout=0.05)(
            environ, lambda _s, _h, _e=None: None
        )
    )
    assert next(it) == b"initial"
    t0 = time.monotonic()
    it.close()
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0
    unblock_worker.set()
    assert worker_exited.wait(timeout=2)


def test_wsgi_stream_write_lifecycle_error_and_deferred_start_regressions():
    # 1. No eager prefetch or premature close() of a 1-chunk iterable before first next()
    #    (important for HEAD requests or middleware replacing the response).
    events = []

    class OneChunkResource:
        def __iter__(self):
            events.append("iter")
            return self

        def __init__(self):
            self._yielded = False

        def __next__(self):
            if not self._yielded:
                self._yielded = True
                events.append("next-1")
                return b"only-chunk"
            events.append("next-eof")
            raise StopIteration

        def close(self):
            events.append("close")

    def one_chunk_app(environ, start_response):
        start_response("200 OK", [("Content-Type", "text/plain")])
        return OneChunkResource()

    @middleware
    def replace_on_head(request, next_call):
        resp = next_call(request)
        if request.method == "HEAD":
            return PlainTextResponse(b"", status_code=resp.status_code)
        return resp

    def run_validated(app, method="GET"):
        env = {}
        setup_testing_defaults(env)
        env["REQUEST_METHOD"] = method
        env["QUERY_STRING"] = ""
        captured = []

        def sr(status, headers, exc_info=None):
            captured.append((status, list(headers)))
            return lambda _b: None

        res = validator(app)(env, sr)
        try:
            return captured, list(res)
        finally:
            if hasattr(res, "close"):
                res.close()

    _, head_body = run_validated(
        replace_on_head(stream_write(one_chunk_app)), method="HEAD"
    )
    assert head_body == [b""]
    # Body iterable was NEVER iterated before replacement closed it.
    assert "next-1" not in events
    assert events == ["iter", "close"]

    # On normal GET, chunks are pulled strictly on demand (no premature EOF/close after 1st next).
    events.clear()
    environ = {}
    setup_testing_defaults(environ)
    body_iter = iter(stream_write(one_chunk_app)(environ, lambda _s, _h, _e=None: None))
    try:
        assert events == ["iter"]
        assert next(body_iter) == b"only-chunk"
        assert events == ["iter", "next-1"]
        with pytest.raises(StopIteration):
            next(body_iter)
        assert events == ["iter", "next-1", "next-eof", "close"]
    finally:
        body_iter.close()

    # 2. Early close() propagates errors from app's finally block and app_iter.close().
    def finally_error_write_app(environ, start_response):
        write = start_response("200 OK", [])
        try:
            while True:
                write(b"x")
        finally:
            raise RuntimeError("finally cleanup failed")

    environ = {}
    setup_testing_defaults(environ)
    it = iter(
        stream_write(finally_error_write_app, close_timeout=2.0)(
            environ, lambda _s, _h, _e=None: None
        )
    )
    assert next(it) == b"x"
    with pytest.raises(RuntimeError, match="finally cleanup failed"):
        it.close()

    class FailingCloseIter:
        def __iter__(self):
            return self

        def __next__(self):
            return b"y"

        def close(self):
            raise RuntimeError("iterable close failed")

    def failing_close_app(environ, start_response):
        start_response("200 OK", [])
        return FailingCloseIter()

    it = iter(
        stream_write(failing_close_app, close_timeout=2.0)(
            environ, lambda _s, _h, _e=None: None
        )
    )
    with pytest.raises(RuntimeError, match="iterable close failed"):
        it.close()

    # 3. Worker failure followed by BaseException in app_iter.close() wakes next() without hanging.
    class FatalCloseError(BaseException):
        pass

    class FatalCloseIter:
        def __iter__(self):
            return self

        def __next__(self):
            raise ValueError("body boom")

        def close(self):
            raise FatalCloseError("fatal close")

    def fatal_close_app(environ, start_response):
        start_response("200 OK", [])
        return FatalCloseIter()

    it = iter(
        stream_write(fatal_close_app, close_timeout=2.0)(
            environ, lambda _s, _h, _e=None: None
        )
    )
    try:
        with pytest.raises(FatalCloseError, match="fatal close"):
            next(it)
    finally:
        it.close()

    # 4. Pre-output exc_info replacement (200 -> 500 before any write/return) is hidden from
    #    @middleware so middleware only sees the final 500 status (e.g. cache policy safety).
    seen_statuses = []

    @middleware
    def cache_only_200(request, next_call):
        resp = next_call(request)
        seen_statuses.append(resp.status_code)
        if resp.status_code == 200:
            resp.headers["Cache-Control"] = "public, max-age=60"
        return resp

    def replace_before_output_app(environ, start_response):
        start_response("200 OK", [("X-Stage", "1")])
        try:
            raise ValueError("pre-output failure")
        except ValueError:
            start_response(
                "500 Internal Server Error",
                [("X-Stage", "2"), ("Content-Type", "text/plain")],
                sys.exc_info(),
            )
            return [b"error-body"]

    captured_start, result = run_validated(
        cache_only_200(stream_write(replace_before_output_app))
    )
    assert seen_statuses == [500]
    assert result == [b"error-body"]
    assert captured_start[0][0].startswith("500")
    header_names = {k.lower() for k, _ in captured_start[0][1]}
    assert "cache-control" not in header_names

    # 5. Uncaught exception after start_response("200", []) but before any write/return
    #    propagates synchronously so @middleware try/except can catch it.
    @middleware
    def catch_runtime(request, next_call):
        try:
            return next_call(request)
        except RuntimeError as exc:
            return PlainTextResponse(f"caught:{exc}", status_code=500)

    def raise_after_start_before_output_app(environ, start_response):
        start_response("200 OK", [("Content-Type", "text/plain")])
        raise RuntimeError("boom-before-output")

    captured_start, result = run_validated(
        catch_runtime(stream_write(raise_after_start_before_output_app))
    )
    assert captured_start[0][0].startswith("500")
    assert b"".join(result) == b"caught:boom-before-output"


def test_wsgi_stream_write_exc_info_gc_delayed_204_and_multithread():
    import gc
    import sys
    import threading
    import weakref
    from wsgiref.util import setup_testing_defaults

    # 1. exc_info traceback frames from both initial and delayed start_response
    #    are released immediately (not retained while waiting for the first chunk).
    class FrameToken:
        pass

    token_ref_holder = []

    def streaming_error_app(environ, start_response):
        def trigger():
            marker = FrameToken()
            token_ref_holder.append(weakref.ref(marker))
            try:
                raise RuntimeError("boom")
            except RuntimeError:
                start_response("500 Internal Server Error", [], sys.exc_info())

        trigger()
        yield b"chunk-1"
        yield b"chunk-2"

    environ = {}
    setup_testing_defaults(environ)
    body = iter(
        stream_write(streaming_error_app)(environ, lambda _s, _h, _e=None: None)
    )
    try:
        assert next(body) == b"chunk-1"
        gc.collect()
        assert len(token_ref_holder) == 1
        assert token_ref_holder[0]() is None
        assert next(body) == b"chunk-2"
    finally:
        body.close()

    delayed_ref_holder = []
    exc_applied = threading.Event()
    release_first_chunk = threading.Event()

    def delayed_exc_streaming_app(environ, start_response):
        start_response("200 OK", [])

        def gen():
            def trigger():
                marker = FrameToken()
                delayed_ref_holder.append(weakref.ref(marker))
                try:
                    raise RuntimeError("delayed boom")
                except RuntimeError:
                    start_response("500 Internal Server Error", [], sys.exc_info())

            trigger()
            exc_applied.set()
            assert release_first_chunk.wait(timeout=3)
            yield b"recovered"

        return gen()

    environ = {}
    setup_testing_defaults(environ)
    body = iter(
        stream_write(delayed_exc_streaming_app)(environ, lambda _s, _h, _e=None: None)
    )
    first_chunk_box = []
    puller = threading.Thread(target=lambda: first_chunk_box.append(next(body)))
    puller.start()
    try:
        assert exc_applied.wait(timeout=3)
        # Give consumer thread a moment to finish pipe.reply() and block in pipe.take().
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            gc.collect()
            if delayed_ref_holder and delayed_ref_holder[0]() is None:
                break
            time.sleep(0.01)
        assert len(delayed_ref_holder) == 1
        assert delayed_ref_holder[0]() is None
    finally:
        release_first_chunk.set()
        puller.join(timeout=3)
        body.close()
    assert first_chunk_box == [b"recovered"]

    # 2. Delayed start_response on an empty 204 iterator defers app_iter.close()
    #    until caller invokes next() or close(), and propagates close() errors.
    for close_directly in (True, False):
        events = []

        class DelayedEmpty204:
            def __iter__(self):
                return self

            def __next__(self):
                events.append("start")
                start_ref[0]("204 No Content", [])
                raise StopIteration

            def close(self):
                events.append("close")
                raise RuntimeError("delayed 204 close boom")

        start_ref = []

        def delayed_204_app(environ, start_response):
            start_ref.clear()
            start_ref.append(start_response)
            return DelayedEmpty204()

        environ = {}
        setup_testing_defaults(environ)
        it = iter(
            stream_write(delayed_204_app, close_timeout=2.0)(
                environ, lambda _s, _h, _e=None: None
            )
        )
        assert events == ["start"]
        if close_directly:
            with pytest.raises(RuntimeError, match="delayed 204 close boom"):
                it.close()
            assert events == ["start", "close"]
        else:
            try:
                with pytest.raises(RuntimeError, match="delayed 204 close boom"):
                    next(it)
                assert events == ["start", "close"]
            finally:
                it.close()

    # 3. Finite close_timeout ALWAYS snapshots environ with wsgi.multithread=True
    #    regardless of caller's wsgi.multithread flag, isolating outer post-close edits.
    for orig_multithread in (False, True):
        seen_state = []
        entered = threading.Event()
        release = threading.Event()
        worker_done = threading.Event()

        def snapshot_check_app(environ, start_response):
            write = start_response("200 OK", [])
            try:
                write(b"first")
                write(b"second")
            finally:
                entered.set()
                release.wait(timeout=3)
                seen_state.append((environ["wsgi.multithread"], environ["PATH_INFO"]))
                environ["REMOTE_USER"] = "worker-only"
                environ["shared.nested"]["from_worker"] = True
                worker_done.set()
            return []

        nested_state = {}
        base_env = {"PATH_INFO": "/mounted", "shared.nested": nested_state}
        setup_testing_defaults(base_env)
        base_env["wsgi.multithread"] = orig_multithread
        base_env["PATH_INFO"] = "/mounted"
        wrapped_finite = stream_write(snapshot_check_app, close_timeout=0.0)
        it1 = iter(wrapped_finite(base_env, lambda _s, _h, _e=None: None))
        assert next(it1) == b"first"
        it1.close()
        assert entered.wait(timeout=3)
        base_env["PATH_INFO"] = "/restored"
        release.set()
        assert worker_done.wait(timeout=3)
        assert base_env["wsgi.multithread"] is orig_multithread
        assert "REMOTE_USER" not in base_env
        assert seen_state == [(True, "/mounted")]
        # Shallow dict(environ) copy isolates top-level keys while sharing nested mutable objects.
        assert nested_state == {"from_worker": True}

    # Default close_timeout=None passes environ directly (joins worker before return).
    seen_default = []

    def simple_flag_app(environ, start_response):
        seen_default.append(environ["wsgi.multithread"])
        environ["REMOTE_USER"] = "alice"
        start_response("200 OK", [])
        return [b"ok"]

    default_env = {"wsgi.multithread": False}
    setup_testing_defaults(default_env)
    default_env["wsgi.multithread"] = False
    it2 = iter(stream_write(simple_flag_app)(default_env, lambda _s, _h, _e=None: None))
    try:
        assert list(it2) == [b"ok"]
    finally:
        it2.close()
    assert seen_default == [False]
    assert default_env["REMOTE_USER"] == "alice"


def test_wsgi_stream_write_startup_interrupt_and_wsgiref_status_recovery(monkeypatch):
    import io
    import sys
    import threading
    from wsgiref.handlers import SimpleHandler
    from wsgiref.util import setup_testing_defaults

    from baize.wsgi.middleware import _SyncPipe

    # 1. P2: Interrupted startup wait closes the pipe and applies close_timeout join policy,
    #    so the worker wakes immediately on its first start_response/write() and runs finally.
    orig_take = _SyncPipe.take

    # 1a. close_timeout=None: startup interrupted after start_response, before first write().
    after_start = threading.Event()
    cleaned_default = threading.Event()
    take_calls = 0

    def interrupt_second_take(self, *, request_next=True):
        nonlocal take_calls
        take_calls += 1
        if take_calls == 2:
            after_start.set()
            raise TimeoutError("startup deadline")
        return orig_take(self, request_next=request_next)

    def delayed_first_write_app(environ, start_response):
        try:
            write = start_response("200 OK", [("Content-Type", "text/plain")])
            assert after_start.wait(timeout=3)
            # Without pipe.close() on startup interrupt, this write() would deadlock forever.
            write(b"never-sent")
            return []
        finally:
            cleaned_default.set()

    environ = {}
    setup_testing_defaults(environ)
    monkeypatch.setattr(_SyncPipe, "take", interrupt_second_take)
    try:
        with pytest.raises(TimeoutError, match="startup deadline"):
            stream_write(delayed_first_write_app)(environ, lambda _s, _h, _e=None: None)
    finally:
        monkeypatch.setattr(_SyncPipe, "take", orig_take)
    assert cleaned_default.is_set()

    # 1b. Finite close_timeout: startup interrupted while worker is blocked in non-write I/O.
    worker_started = threading.Event()
    unblock_worker = threading.Event()
    cleaned_finite = threading.Event()

    def interrupt_first_take(self, *, request_next=True):
        assert worker_started.wait(timeout=3)
        raise TimeoutError("startup deadline finite")

    def blocked_before_start_app(environ, start_response):
        worker_started.set()
        try:
            unblock_worker.wait(timeout=5)
            write = start_response("200 OK", [])
            write(b"never-sent")
            return []
        finally:
            cleaned_finite.set()

    monkeypatch.setattr(_SyncPipe, "take", interrupt_first_take)
    t0 = time.monotonic()
    try:
        with pytest.raises(TimeoutError, match="startup deadline finite"):
            stream_write(blocked_before_start_app, close_timeout=0.05)(
                environ, lambda _s, _h, _e=None: None
            )
    finally:
        monkeypatch.setattr(_SyncPipe, "take", orig_take)
    assert time.monotonic() - t0 < 1.0
    unblock_worker.set()
    assert cleaned_finite.wait(timeout=3)

    # 2. P2: Outer start_response validation errors (such as wsgiref rejecting an invalid
    #    status) propagate synchronously inside app's start_response() call so legacy apps
    #    can catch and retry with a valid status and exc_info.
    def bad_status_recover_app(environ, start_response):
        try:
            write = start_response("badstatus", [("Content-Type", "text/plain")])
        except (AssertionError, ValueError):
            write = start_response(
                "500 Internal Server Error",
                [("Content-Type", "text/plain")],
                sys.exc_info(),
            )
        write(b"recovered")
        return []

    def run_simple_handler(wsgi_app):
        env = {}
        setup_testing_defaults(env)
        stdout = io.BytesIO()
        stderr = io.StringIO()
        handler = SimpleHandler(io.BytesIO(), stdout, stderr, env)
        handler.run(wsgi_app)
        return stdout.getvalue(), stderr.getvalue()

    @middleware
    def passthrough(request, next_call):
        return next_call(request)

    for candidate in (
        stream_write(bad_status_recover_app),
        passthrough(stream_write(bad_status_recover_app)),
    ):
        out, err = run_simple_handler(candidate)
        assert out.startswith(b"HTTP/1.0 500 Internal Server Error"), out
        assert out.endswith(b"\r\n\r\nrecovered"), out
        assert err == ""


def test_wsgi_stream_write_finally_write_close_and_thread_start_interrupt(monkeypatch):
    import threading
    from wsgiref.util import setup_testing_defaults

    # 1. P2: Legacy generator calling write() inside finally swallows internal _StreamClosed
    #    on early close() and middleware response replacement, while preserving real close errors.
    def footer_write_app(environ, start_response):
        write = start_response("200 OK", [("Content-Type", "text/plain")])

        def gen():
            try:
                yield b"body"
            finally:
                write(b"footer")

        return gen()

    environ = {}
    setup_testing_defaults(environ)
    body = stream_write(footer_write_app)(environ, lambda _s, _h, _e=None: None)
    assert next(iter(body)) == b"body"
    body.close()

    @middleware
    def replace_response(request, next_call):
        next_call(request)
        return PlainTextResponse("replaced")

    replaced = replace_response(stream_write(footer_write_app))(
        environ, lambda _s, _h, _e=None: None
    )
    try:
        assert b"".join(replaced) == b"replaced"
    finally:
        if hasattr(replaced, "close"):
            replaced.close()

    # Genuine cleanup error in generator finally still propagates.
    def real_close_error_app(environ, start_response):
        start_response("200 OK", [("Content-Type", "text/plain")])

        def gen():
            try:
                yield b"body"
            finally:
                raise RuntimeError("real cleanup error")

        return gen()

    body_err = stream_write(real_close_error_app)(environ, lambda _s, _h, _e=None: None)
    assert next(iter(body_err)) == b"body"
    with pytest.raises(RuntimeError, match="real cleanup error"):
        body_err.close()

    # If iterator.close() raises a real error while app_iter.close() calls write()
    # (triggering _StreamClosed), the real error is preserved instead of masked.
    def real_error_plus_footer_app(environ, start_response):
        write = start_response("200 OK", [("Content-Type", "text/plain")])

        class FailingIter:
            def __iter__(self):
                return self

            def __next__(self):
                return b"body"

            def close(self):
                raise RuntimeError("iterator cleanup failed")

        class FooterIterable:
            def __iter__(self):
                return FailingIter()

            def close(self):
                write(b"footer")

        return FooterIterable()

    body_both = stream_write(real_error_plus_footer_app)(
        environ, lambda _s, _h, _e=None: None
    )
    assert next(iter(body_both)) == b"body"
    with pytest.raises(RuntimeError, match="iterator cleanup failed"):
        body_both.close()

    # 2. P3: Interrupting Thread.start() before launch propagates the original error
    #    without joining an unstarted thread; interrupting after launch closes the pipe
    #    so the worker unblocks and runs finally.
    orig_start = threading.Thread.start

    def fail_before_launch(self):
        raise KeyboardInterrupt("interrupted before start")

    monkeypatch.setattr(threading.Thread, "start", fail_before_launch)
    try:
        with pytest.raises(KeyboardInterrupt, match="interrupted before start"):
            stream_write(lambda e, sr: [b"ok"])(environ, lambda _s, _h, _e=None: None)
    finally:
        monkeypatch.setattr(threading.Thread, "start", orig_start)

    worker_cleaned = threading.Event()

    def start_response_app(environ, start_response):
        try:
            start_response("200 OK", [])
            return [b"ok"]
        finally:
            worker_cleaned.set()

    def interrupt_after_launch(self):
        orig_start(self)
        raise KeyboardInterrupt("interrupted after start")

    monkeypatch.setattr(threading.Thread, "start", interrupt_after_launch)
    try:
        with pytest.raises(KeyboardInterrupt, match="interrupted after start"):
            stream_write(start_response_app)(environ, lambda _s, _h, _e=None: None)
    finally:
        monkeypatch.setattr(threading.Thread, "start", orig_start)
    assert worker_cleaned.wait(timeout=3)


def test_wsgi_stream_write_exc_info_context_wsgiref_and_non_error():
    import threading
    import traceback

    # 1. P3: wsgiref commits headers on an empty yielded chunk b"" and uses a bare
    #    `raise` when start_response(..., exc_info) is called afterwards. stream_write
    #    must restore the active exception context on the request thread so wsgiref
    #    re-raises the real application exception with its original traceback (not
    #    `RuntimeError: No active exception to reraise`), both standalone and under
    #    @middleware.
    def failing_helper():
        raise ValueError("real app error")

    cleaned = []

    def empty_chunk_then_exc_app(environ, start_response):
        start_response("200 OK", [("Content-Type", "text/plain")])

        def body():
            try:
                yield b""
                try:
                    failing_helper()
                except ValueError:
                    start_response(
                        "500 Internal Server Error",
                        [("Content-Type", "text/plain")],
                        sys.exc_info(),
                    )
                    yield b"fallback"
            finally:
                cleaned.append(True)

        return body()

    @middleware
    def passthrough(request, next_call):
        return next_call(request)

    def run_wsgiref(wsgi_app):
        stdout = BytesIO()
        stderr = StringIO()
        env = {
            "REQUEST_METHOD": "GET",
            "PATH_INFO": "/",
            "SERVER_PROTOCOL": "HTTP/1.1",
            "SERVER_NAME": "localhost",
            "SERVER_PORT": "80",
        }
        handler = SimpleHandler(BytesIO(), stdout, stderr, env)
        handler.run(wsgi_app)
        return stdout.getvalue(), stderr.getvalue()

    cleaned.clear()
    _, direct_err = run_wsgiref(empty_chunk_then_exc_app)
    assert "ValueError: real app error" in direct_err
    assert cleaned == [True]

    before_threads = {t.ident for t in threading.enumerate()}
    for wrapped in (
        stream_write(empty_chunk_then_exc_app),
        passthrough(stream_write(empty_chunk_then_exc_app)),
    ):
        cleaned.clear()
        _, err_text = run_wsgiref(wrapped)
        assert "ValueError: real app error" in err_text
        assert "RuntimeError: No active exception to reraise" not in err_text
        assert "failing_helper" in err_text
        if "During handling of the above exception" not in direct_err:
            # Python 3.11+ wsgiref uses bare `raise`; older versions construct a new exc.
            assert "handle_start" not in err_text
            assert "During handling of the above exception" not in err_text
        assert cleaned == [True]
    assert {t.ident for t in threading.enumerate()} - before_threads == set()

    # 1b. Direct bare-raise start_response (as in Python 3.11+ wsgiref) preserves
    #     the exact exception, traceback, and clean __context__ on every Python.
    bare_headers_sent = False

    def bare_raise_start(status, headers, exc_info=None):
        nonlocal bare_headers_sent
        if exc_info is not None and bare_headers_sent:
            raise
        return lambda _b: None

    environ_bare = {}
    setup_testing_defaults(environ_bare)
    body_bare = iter(
        stream_write(empty_chunk_then_exc_app)(environ_bare, bare_raise_start)
    )
    assert next(body_bare) == b""
    bare_headers_sent = True
    with pytest.raises(ValueError, match="real app error") as bare_excinfo:
        next(body_bare)
    assert bare_excinfo.value.__context__ is None
    bare_frames = [
        frame.name for frame in traceback.extract_tb(bare_excinfo.value.__traceback__)
    ]
    assert "failing_helper" in bare_frames
    assert "handle_start" not in bare_frames

    # 2. Non-error recovery path on a PEP 3333 server that does NOT commit headers
    #    on b"": start_response(..., exc_info) succeeds, and restoring the exception
    #    context neither pollutes err.__traceback__ with handle_start nor clobbers
    #    err.__context__ even when the request thread itself has an active exception.
    inspected = {}

    def recoverable_exc_app(environ, start_response):
        start_response("200 OK", [("Content-Type", "text/plain")])

        def body():
            yield b""
            try:
                try:
                    raise KeyError("root cause")
                except KeyError:
                    raise ValueError("recoverable error")
            except ValueError as err:
                start_response(
                    "500 Internal Server Error",
                    [("Content-Type", "text/plain")],
                    sys.exc_info(),
                )
                inspected["context"] = err.__context__
                inspected["frames"] = [
                    frame.name for frame in traceback.extract_tb(err.__traceback__)
                ]
                yield b"recovered"

        return body()

    statuses = []
    environ = {}
    setup_testing_defaults(environ)

    def pep3333_start(status, headers, exc_info=None):
        statuses.append(status)
        return lambda _b: None

    try:
        raise RuntimeError("outer request thread error")
    except RuntimeError:
        chunks = list(stream_write(recoverable_exc_app)(environ, pep3333_start))
    assert statuses == ["200 OK", "500 Internal Server Error"]
    assert b"".join(chunks) == b"recovered"
    assert isinstance(inspected["context"], KeyError)
    assert inspected["context"].args == ("root cause",)
    assert "handle_start" not in inspected["frames"]

    # 3. When start_response raises a different error (e.g. wsgiref hop-by-hop
    #    AssertionError) during exc_info handling, that error propagates with the
    #    original exception as __context__ and without handle_start in its traceback.
    def bad_header_on_exc_app(environ, start_response):
        start_response("200 OK", [("Content-Type", "text/plain")])

        def body():
            try:
                failing_helper()
            except ValueError:
                start_response(
                    "500 Internal Server Error",
                    [("Connection", "close")],
                    sys.exc_info(),
                )
                yield b"unreachable"

        return body()

    def rejecting_start(status, headers, exc_info=None):
        if any(k.lower() == "connection" for k, _ in headers):
            raise AssertionError("Hop-by-hop header not allowed")
        return lambda _b: None

    with pytest.raises(
        AssertionError, match="Hop-by-hop header not allowed"
    ) as excinfo:
        list(stream_write(bad_header_on_exc_app)(environ, rejecting_start))
    ctx = excinfo.value.__context__
    assert isinstance(ctx, ValueError)
    assert str(ctx) == "real app error"
    assert "handle_start" not in [
        frame.name for frame in traceback.extract_tb(ctx.__traceback__)
    ]


def test_wsgi_response_list_headers_respects_mutable_headers_subclass_hooks():
    """
    WSGI BaseResponse.list_headers(as_bytes=False) emits repeated Set-Cookie headers
    for ordinary MutableHeaders and third-party multimaps, respects subclass items() /
    __getitem__() / __iter__() / getlist() / multi_items() hooks, and never
    implicitly re-expands Set-Cookie entries omitted by items() or __getitem__().
    """
    from wsgiref.util import setup_testing_defaults

    import httpx

    from baize.datastructures import MutableHeaders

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

    def run_response(resp):
        environ = {}
        setup_testing_defaults(environ)
        captured = []

        def start_response(status, headers, exc_info=None):
            captured.append(headers)
            return lambda _b: None

        list(resp(environ, start_response))
        return captured[0]

    # 1. Ordinary MutableHeaders emits repeated Set-Cookie headers normally.
    r_plain = PlainTextResponse(
        "ok", headers=[("set-cookie", "a=1"), ("set-cookie", "b=2")]
    )
    assert [v for k, v in run_response(r_plain) if k == "set-cookie"] == ["a=1", "b=2"]

    # 2. items() returning only the last cookie removes the earlier sensitive cookie
    #    (MUST NOT re-expand hidden secret=1 from getlist()).
    r_last = PlainTextResponse("ok")
    r_last.headers = KeepOnlyLastCookieItems(raw)
    assert [v for k, v in run_response(r_last) if k == "set-cookie"] == ["theme=dark"]

    # 3. items() excluding x-secret & redacting x-token respects items() verbatim
    #    and never adds back omitted secret=1 cookie.
    r_items = PlainTextResponse("ok")
    r_items.headers = FilteredItemsHeaders(raw)
    h_items = run_response(r_items)
    assert ("x-secret", "do-not-send") not in h_items
    assert ("x-token", "raw-token") not in h_items
    assert ("x-token", "REDACTED") in h_items
    assert ("x-public", "ok") in h_items
    assert [v for k, v in h_items if k == "set-cookie"] == ["theme=dark"]

    # 4. items() excluding set-cookie sends zero set-cookie headers.
    r_excl = PlainTextResponse("ok")
    r_excl.headers = ExcludeCookiesItems(raw)
    assert [v for k, v in run_response(r_excl) if k == "set-cookie"] == []

    # 5. items() redacting set-cookie sends only the redacted value.
    r_redact = PlainTextResponse("ok")
    r_redact.headers = RedactCookiesItems(raw)
    assert [v for k, v in run_response(r_redact) if k == "set-cookie"] == ["REDACTED"]

    # 6. __getitem__() redacting x-token and set-cookie is never bypassed.
    r_getitem = PlainTextResponse("ok")
    r_getitem.headers = RedactViaGetItem(raw)
    h_getitem = run_response(r_getitem)
    assert ("x-token", "REDACTED") in h_getitem
    assert ("x-token", "raw-token") not in h_getitem
    assert [v for k, v in h_getitem if k == "set-cookie"] == ["REDACTED"]

    # 7. __iter__() excluding x-secret drops x-secret while keeping double Set-Cookie;
    #    excluding set-cookie drops all Set-Cookie entries.
    r_iter = PlainTextResponse("ok")
    r_iter.headers = ExcludeSecretKeyViaIter(raw)
    h_iter = run_response(r_iter)
    assert ("x-secret", "do-not-send") not in h_iter
    assert [v for k, v in h_iter if k == "set-cookie"] == ["secret=1", "theme=dark"]

    r_iter_nc = PlainTextResponse("ok")
    r_iter_nc.headers = ExcludeCookiesViaIter(raw)
    assert [v for k, v in run_response(r_iter_nc) if k == "set-cookie"] == []

    # 8. getlist() filtering drops sensitive cookie even when LAST, drops x-secret,
    #    redacts x-token, and preserves multiple safe Set-Cookie headers.
    r_getlist = PlainTextResponse("ok")
    r_getlist.headers = FilterViaGetlist(raw_secret_last)
    h_getlist = run_response(r_getlist)
    assert ("x-secret", "do-not-send") not in h_getlist
    assert ("x-token", "REDACTED") in h_getlist
    assert [v for k, v in h_getlist if k == "set-cookie"] == ["theme=dark", "lang=en"]

    # 9. multi_items() explicitly filters sensitive cookie and preserves multiple safe ones.
    r_multi = PlainTextResponse("ok")
    r_multi.headers = FilterViaMultiItems(raw_secret_last)
    h_multi = run_response(r_multi)
    assert ("x-secret", "do-not-send") not in h_multi
    assert ("x-token", "REDACTED") in h_multi
    assert [v for k, v in h_multi if k == "set-cookie"] == ["theme=dark", "lang=en"]

    # 10. Third-party multimap (httpx.Headers) preserves repeated Set-Cookie headers.
    r_ext = PlainTextResponse("ok")
    r_ext.headers = httpx.Headers([("set-cookie", "a=1"), ("set-cookie", "b=2")])  # type: ignore[assignment]
    assert [v for k, v in run_response(r_ext) if k == "set-cookie"] == ["a=1", "b=2"]


def test_wsgi_stream_write_worker_stop_iteration_not_treated_as_eof():
    """
    When a WSGI app wrapped by stream_write() raises StopIteration after writing
    a chunk (e.g. next() on an empty iterator), _StreamBody.__next__() converts
    it to RuntimeError with __cause__ set instead of treating it as normal EOF,
    while genuine normal EOF remains unaffected.
    """
    from wsgiref.util import setup_testing_defaults

    environ = {}
    setup_testing_defaults(environ)

    @stream_write
    def broken_app(env, start_response):
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        write(b"partial")
        next(iter(()))
        return []

    chunks = []
    it = iter(broken_app(environ, lambda _s, _h, _e=None: None))
    chunks.append(next(it))
    assert chunks == [b"partial"]
    with pytest.raises(RuntimeError, match="StopIteration") as excinfo:
        next(it)
    assert isinstance(excinfo.value.__cause__, StopIteration)

    # Genuine normal EOF (write() + iterable) still finishes normally.
    @stream_write
    def ok_app(env, start_response):
        write = start_response("200 OK", [("Content-Type", "text/plain")])
        write(b"part1-")
        return [b"part2"]

    assert b"".join(ok_app(environ, lambda _s, _h, _e=None: None)) == b"part1-part2"


def test_wsgi_headers_subclass_append_redaction_virtual_ct_and_clear():
    """
    WSGI responses honor subclass __getitem__ during append() (never emitting a
    redacted raw value), honor virtual Content-Type in SmallResponse.__call__()
    via __contains__, and honor custom __delitem__ during clear().
    """
    from wsgiref.util import setup_testing_defaults

    from baize.datastructures import MutableHeaders

    def run_response(resp):
        environ = {}
        setup_testing_defaults(environ)
        captured = []

        def start_response(status, headers, exc_info=None):
            captured.append(headers)
            return lambda _b: None

        list(resp(environ, start_response))
        return captured[0]

    # 1. append() uses public __getitem__ so redacted raw secret is never emitted.
    class RedactSecretValue(MutableHeaders):
        def __getitem__(self, key: str) -> str:
            val = super().__getitem__(key)
            return "REDACTED" if val == "secret" else val

    r1 = PlainTextResponse("ok")
    r1.headers = RedactSecretValue([("x-token", "secret")])
    r1.headers.append("x-token", "extra")
    h1 = run_response(r1)
    assert ("x-token", "REDACTED, extra") in h1
    assert all("secret" not in v for _, v in h1)

    # 2. Virtual Content-Type supplied via __getitem__ is preserved by SmallResponse.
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
    h2 = run_response(r2)
    assert [v for k, v in h2 if k == "content-type"] == ["application/vnd.custom"]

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
    h3 = run_response(r3)
    assert all(k != "x-secret" for k, _ in h3)


def test_wsgi_stream_write_forwards_empty_chunk_before_start_response():
    """
    Standalone stream_write() forwards leading b"" chunks yielded before
    start_response() so callers can advance state before the next pull, while
    still rejecting non-empty chunks or EOF before start_response().
    """
    import threading
    from wsgiref.util import setup_testing_defaults

    # 1. Cooperative app yields b"" before start_response and waits for caller
    #    progress before calling start_response on the next pull (must NOT hang).
    caller_progress = threading.Event()
    starts = []

    def cooperative_app(environ, start_response):
        def gen():
            yield b""
            yield b""
            assert caller_progress.wait(timeout=2.0)
            write = start_response("200 OK", [("Content-Type", "text/plain")])
            write(b"w-")
            yield b"done"

        return gen()

    environ = {}
    setup_testing_defaults(environ)
    it = iter(
        stream_write(cooperative_app)(
            environ,
            lambda s, h, _e=None: starts.append((s, list(h))),
        )
    )
    try:
        assert starts == []
        assert next(it) == b""
        assert starts == []
        assert next(it) == b""
        assert starts == []
        caller_progress.set()
        assert next(it) == b"w-"
        assert starts == [("200 OK", [("Content-Type", "text/plain")])]
        assert next(it) == b"done"
        with pytest.raises(StopIteration):
            next(it)
    finally:
        it.close()

    # 2. Leading b"" followed by non-empty chunk without start_response still raises.
    def bad_nonempty_after_empty(environ, start_response):
        def gen():
            yield b""
            yield b"oops"

        return gen()

    environ2 = {}
    setup_testing_defaults(environ2)
    it2 = iter(
        stream_write(bad_nonempty_after_empty)(environ2, lambda _s, _h, _e=None: None)
    )
    try:
        assert next(it2) == b""
        with pytest.raises(
            RuntimeError,
            match="yielded a non-empty chunk before calling 'start_response'",
        ):
            next(it2)
    finally:
        it2.close()

    # 3. Leading b"" followed by EOF without start_response still raises.
    def bad_eof_after_empty(environ, start_response):
        def gen():
            yield b""

        return gen()

    environ3 = {}
    setup_testing_defaults(environ3)
    it3 = iter(
        stream_write(bad_eof_after_empty)(environ3, lambda _s, _h, _e=None: None)
    )
    try:
        assert next(it3) == b""
        with pytest.raises(
            RuntimeError, match="returned without calling 'start_response'"
        ):
            next(it3)
    finally:
        it3.close()

    # 4. Finite leading b"" (not waiting on outer caller) also succeeds under @middleware.
    def finite_empty_before_start(environ, start_response):
        def gen():
            yield b""
            start_response("200 OK", [("X-Finite", "1")])
            yield b"ok"

        return gen()

    @middleware
    def passthrough(request, next_call):
        return next_call(request)

    environ4 = {}
    setup_testing_defaults(environ4)
    mw_starts = []
    body4 = b"".join(
        passthrough(stream_write(finite_empty_before_start))(
            environ4, lambda s, h, _e=None: mw_starts.append((s, list(h)))
        )
    )
    assert body4 == b"ok"
    assert ("x-finite", "1") in [(k.lower(), v) for k, v in mw_starts[0][1]]


def test_wsgi_filtered_httpx_headers_subclass_end_to_end():
    from wsgiref.util import setup_testing_defaults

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

    def run_wsgi(app):
        environ = {}
        setup_testing_defaults(environ)
        captured = []

        def start_response(status, response_headers, exc_info=None):
            captured.append((status, list(response_headers)))

        body = b"".join(app(environ, start_response))
        return captured[0][1], body

    # 1. Filtered httpx.Headers passed to response constructor.
    hdrs1, body1 = run_wsgi(
        PlainTextResponse("hello", headers=FilteredHttpxHeaders(raw))
    )
    assert body1 == b"hello"
    lower1 = [(k.lower(), v) for k, v in hdrs1]
    assert all(k != "x-internal" for k, _ in lower1)
    assert ("x-public", "ok") in lower1
    assert [v for k, v in lower1 if k == "set-cookie"] == ["theme=dark"]

    # 2. Filtered httpx.Headers assigned directly to response.headers.
    resp2 = PlainTextResponse("hello")
    resp2.headers = FilteredHttpxHeaders(raw)  # type: ignore[assignment]
    hdrs2, body2 = run_wsgi(resp2)
    assert body2 == b"hello"
    lower2 = [(k.lower(), v) for k, v in hdrs2]
    assert all(k != "x-internal" for k, _ in lower2)
    assert ("x-public", "ok") in lower2
    assert [v for k, v in lower2 if k == "set-cookie"] == ["theme=dark"]

    # 3. Native httpx.Headers preserves repeated Set-Cookie on WSGI wire.
    hdrs3, _ = run_wsgi(PlainTextResponse("hello", headers=httpx.Headers(raw)))
    assert [v for k, v in hdrs3 if k.lower() == "set-cookie"] == [
        "secret=1; HttpOnly",
        "theme=dark",
    ]


def test_wsgi_stream_write_thread_start_interruption(monkeypatch):
    import threading
    from wsgiref.util import setup_testing_defaults

    # 1. Interruption after the OS thread is spawned but before _started is set
    #    closes the pipe so worker() exits immediately without invoking app().
    release_worker = threading.Event()
    worker_done = threading.Event()
    app_called = []
    real_thread = threading.Thread
    spawned = []

    class InterruptedBeforeStartedThread:
        def __init__(self, *, target, args=(), name=None, daemon=None):
            def delayed_target():
                try:
                    assert release_worker.wait(timeout=5)
                    target(*args)
                finally:
                    worker_done.set()

            self._inner = real_thread(target=delayed_target, name=name, daemon=daemon)
            spawned.append(self._inner)

        def start(self):
            self._inner.start()
            raise KeyboardInterrupt("interrupted during Thread.start()")

        def is_alive(self):
            return False

        def join(self, timeout=None):
            self._inner.join(timeout=timeout)

    def never_run_app(environ, start_response):
        app_called.append(True)
        start_response("200 OK", [])
        return [b"should-not-run"]

    monkeypatch.setattr(threading, "Thread", InterruptedBeforeStartedThread)
    environ = {}
    setup_testing_defaults(environ)
    try:
        with pytest.raises(KeyboardInterrupt, match="interrupted during Thread.start"):
            stream_write(never_run_app)(environ, lambda _s, _h, _e=None: None)
    finally:
        release_worker.set()
        for t in spawned:
            t.join(timeout=5)

    assert worker_done.wait(timeout=5)
    assert app_called == []

    # 2. Interruption after the worker has started still wakes and joins the thread.
    entered = threading.Event()
    cleaned = threading.Event()
    joined = []

    class InterruptedAfterStartedThread(real_thread):
        def start(self):
            super().start()
            assert entered.wait(timeout=5)
            raise KeyboardInterrupt("interrupted after worker entered")

        def join(self, timeout=None):
            joined.append(True)
            super().join(timeout=timeout)

    def blocked_app(environ, start_response):
        entered.set()
        try:
            start_response("200 OK", [])
            return [b"body"]
        finally:
            cleaned.set()

    monkeypatch.setattr(threading, "Thread", InterruptedAfterStartedThread)
    with pytest.raises(KeyboardInterrupt, match="interrupted after worker entered"):
        stream_write(blocked_app, close_timeout=2.0)(
            environ, lambda _s, _h, _e=None: None
        )

    assert joined == [True]
    assert cleaned.is_set()
