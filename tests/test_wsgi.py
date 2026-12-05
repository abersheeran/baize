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

from baize.datastructures import Address, FormData, UploadFile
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
