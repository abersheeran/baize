import os
import tempfile

import pytest

from baize.datastructures import (
    URL,
    ContentType,
    Cookie,
    FormData,
    Headers,
    MediaType,
    MutableHeaders,
    MutableMultiMapping,
    QueryParams,
    UploadFile,
)


def test_url():
    u = URL("https://example.org:123/path/to/somewhere?abc=123#anchor")
    assert u.scheme == "https"
    assert u.hostname == "example.org"
    assert u.port == 123
    assert u.netloc == "example.org:123"
    assert u.username is None
    assert u.password is None
    assert u.path == "/path/to/somewhere"
    assert u.query == "abc=123"
    assert u.fragment == "anchor"

    new = u.replace(scheme="http")
    assert new == "http://example.org:123/path/to/somewhere?abc=123#anchor"
    assert new.scheme == "http"

    new = u.replace(port=None)
    assert new == "https://example.org/path/to/somewhere?abc=123#anchor"
    assert new.port is None

    new = u.replace(hostname="example.com")
    assert new == "https://example.com:123/path/to/somewhere?abc=123#anchor"
    assert new.hostname == "example.com"

    new = URL(**u.components._asdict())
    assert new == u

    ipv6_url = URL("https://[fe::2]:12345")
    new = ipv6_url.replace(port=8080)
    assert new == "https://[fe::2]:8080"

    new = ipv6_url.replace(username="username", password="password")
    assert new == "https://username:password@[fe::2]:12345"
    assert new.netloc == "username:password@[fe::2]:12345"

    ipv6_url = URL("https://[fe::2]")
    new = ipv6_url.replace(port=123)
    assert new == "https://[fe::2]:123"

    url = URL("http://u:p@host/")
    assert url.replace(hostname="bar") == URL("http://u:p@bar/")

    url = URL("http://u:p@host:80")
    assert url.replace(port=88) == URL("http://u:p@host:88")


def test_url_query_params():
    u = URL("https://example.org/path/?page=3")
    assert u.query == "page=3"
    u = u.include_query_params(page=4)
    assert str(u) == "https://example.org/path/?page=4"
    u = u.include_query_params(search="testing")
    assert str(u) == "https://example.org/path/?page=4&search=testing"
    u = u.replace_query_params(order="name")
    assert str(u) == "https://example.org/path/?order=name"
    u = u.remove_query_params("order")
    assert str(u) == "https://example.org/path/"


def test_hidden_password():
    u = URL("https://example.org/path/to/somewhere")
    assert repr(u) == "URL('https://example.org/path/to/somewhere')"

    u = URL("https://username@example.org/path/to/somewhere")
    assert repr(u) == "URL('https://username@example.org/path/to/somewhere')"

    u = URL("https://username:password@example.org/path/to/somewhere")
    assert repr(u) == "URL('https://username:********@example.org/path/to/somewhere')"


def test_url_from_scope():
    u = URL(
        scope={"path": "/path/to/somewhere", "query_string": b"abc=123", "headers": []}
    )
    assert u == "/path/to/somewhere?abc=123"
    assert repr(u) == "URL('/path/to/somewhere?abc=123')"

    u = URL(
        scope={
            "scheme": "https",
            "server": ("example.org", 123),
            "path": "/path/to/somewhere",
            "query_string": b"abc=123",
            "headers": [],
        }
    )
    assert u == "https://example.org:123/path/to/somewhere?abc=123"
    assert repr(u) == "URL('https://example.org:123/path/to/somewhere?abc=123')"

    u = URL(
        scope={
            "scheme": "https",
            "server": ("example.org", 443),
            "path": "/path/to/somewhere",
            "query_string": b"abc=123",
            "headers": [],
        }
    )
    assert u == "https://example.org/path/to/somewhere?abc=123"
    assert repr(u) == "URL('https://example.org/path/to/somewhere?abc=123')"

    u = URL(
        scope={
            "scheme": "https",
            "server": ("127.0.0.1", 80),
            "path": "/path/to/somewhere",
            "query_string": b"abc=123",
            "headers": [(b"host", b"example.org")],
        }
    )
    assert u == "https://example.org/path/to/somewhere?abc=123"
    assert repr(u) == "URL('https://example.org/path/to/somewhere?abc=123')"


def test_url_from_environ():
    u = URL(
        environ={
            "wsgi.url_scheme": "http",
            "SERVER_NAME": "127.0.0.1",
            "SERVER_PORT": "80",
            "PATH_INFO": "/path/to/somewhere",
            "QUERY_STRING": "abc=123",
        }
    )
    assert u == "http://127.0.0.1/path/to/somewhere?abc=123"
    assert repr(u) == "URL('http://127.0.0.1/path/to/somewhere?abc=123')"


def test_content_type():
    content_type = ContentType("application/json; charset=utf-8")
    assert content_type == "application/json"
    assert not content_type == 0
    assert content_type in ("application/json", "")
    assert content_type.options == {"charset": "utf-8"}
    assert str(content_type) == "application/json; charset=utf-8"
    assert repr(content_type) == "<ContentType: application/json; charset=utf-8>"


def test_cookie():
    cookie = Cookie("session", "1234567890", path="/", httponly=True)
    assert cookie == "session=1234567890; path=/; httponly; samesite=lax"
    assert cookie == b"session=1234567890; path=/; httponly; samesite=lax"
    assert cookie == Cookie("session", "1234567890", path="/", httponly=True)
    assert cookie != 1234567890
    assert repr(cookie) == "<Cookie session: 1234567890>"


def test_media_type():
    assert MediaType("text/html").match("text/html")
    assert not MediaType("text/html").match("text/plain")
    assert MediaType("text/*").match("text/html")
    assert MediaType("*/*").is_all_types
    assert MediaType("*/*").match("text/html")
    assert str(MediaType("text/html")) == "text/html"
    assert str(MediaType("text")) == "text"
    assert repr(MediaType("text/html")) == "<MediaType: text/html>"


def test_headers():
    h = Headers([("a", "123"), ("a", "456"), ("b", "789")])
    assert "a" in h
    assert "A" in h
    assert "b" in h
    assert "B" in h
    assert "c" not in h
    assert h["a"] == "123, 456"
    assert h.get("nope", default=None) is None


def test_mutable_headers():
    h = MutableHeaders()
    assert dict(h) == {}
    h["a"] = "1"
    assert dict(h) == {"a": "1"}
    h["a"] = "2"
    assert dict(h) == {"a": "2"}
    h.setdefault("a", "3")
    assert dict(h) == {"a": "2"}
    h.setdefault("b", "4")
    assert dict(h) == {"a": "2", "b": "4"}
    del h["a"]
    assert dict(h) == {"b": "4"}
    h.update({"a": "0"})
    assert dict(h) == {"a": "0", "b": "4"}
    h.append("c", "8")
    assert dict(h) == {"a": "0", "b": "4", "c": "8"}
    h.append("vary", "vary")
    assert dict(h) == {"vary": "vary", "a": "0", "b": "4", "c": "8"}
    h.append("vary", "vary2")
    assert dict(h) == {"vary": "vary, vary2", "a": "0", "b": "4", "c": "8"}

    with pytest.raises(
        ValueError, match="Header values must not contain control characters."
    ):
        h["error"] = "has\r"

    with pytest.raises(
        ValueError, match="Header values must not contain control characters."
    ):
        h["error"] = "has\n"

    with pytest.raises(
        ValueError, match="Header values must not contain control characters."
    ):
        h["error"] = "has\r\n"

    with pytest.raises(
        ValueError, match="Header names must not contain control characters."
    ):
        h["has\n"] = "value"


def test_url_blank_params():
    q = QueryParams("a=123&abc&def&b=456")
    assert "a" in q
    assert "abc" in q
    assert "def" in q
    assert "b" in q
    assert len(q["abc"]) == 0
    assert len(q["a"]) == 3
    assert list(q.keys()) == ["a", "abc", "def", "b"]


def test_queryparams():
    q = QueryParams("a=123&a=456&b=789")
    assert "a" in q
    assert "A" not in q
    assert "c" not in q
    assert q["a"] == "456"
    assert q.get("a") == "456"
    assert q.get("nope", default=None) is None
    assert q.getlist("a") == ["123", "456"]
    assert list(q.keys()) == ["a", "b"]
    assert list(q.values()) == ["456", "789"]
    assert list(q.items()) == [("a", "456"), ("b", "789")]
    assert len(q) == 2
    assert list(q) == ["a", "b"]
    assert dict(q) == {"a": "456", "b": "789"}
    assert str(q) == "a=123&a=456&b=789"
    assert repr(q) == "QueryParams('a=123&a=456&b=789')"
    assert QueryParams({"a": "123", "b": "456"}) == QueryParams(
        [("a", "123"), ("b", "456")]
    )
    assert QueryParams({"a": "123", "b": "456"}) == QueryParams("a=123&b=456")
    assert QueryParams({"a": "123", "b": "456"}) == QueryParams(
        {"b": "456", "a": "123"}
    )
    assert QueryParams() == QueryParams({})
    assert QueryParams([("a", "123"), ("a", "456")]) == QueryParams("a=123&a=456")
    assert QueryParams({"a": "123", "b": "456"}) != "invalid"

    q = QueryParams([("a", "123"), ("a", "456")])
    assert QueryParams(q) == q


def test_sync_upload_file():
    file = UploadFile("file", Headers())
    file.write(b"data" * 512)
    file.write(b"data")
    file.seek(0)
    assert file.read(4 * 128) == b"data" * 128
    file.close()


@pytest.mark.asyncio
async def test_async_upload_file():
    file = UploadFile("file", Headers())
    await file.awrite(b"data" * 512)
    await file.awrite(b"data")
    await file.aseek(0)
    assert await file.aread(4 * 128) == b"data" * 128

    with tempfile.TemporaryDirectory() as directory:
        filepath = os.path.join(directory, "filename")
        await file.asave(filepath)
        with open(filepath, "rb") as f:
            assert f.read() == b"data" * 513

    await file.aclose()


@pytest.mark.asyncio
async def test_async_big_upload_file():
    _copy_spool_max_size = UploadFile.spool_max_size
    UploadFile.spool_max_size = 1024
    try:
        big_file = UploadFile("big-file", Headers())
        await big_file.awrite(b"big-data" * 512)
        await big_file.awrite(b"big-data")
        await big_file.aseek(0)
        assert await big_file.aread(8 * 128) == b"big-data" * 128

        with tempfile.TemporaryDirectory() as directory:
            filepath = os.path.join(directory, "filename")
            await big_file.asave(filepath)
            with open(filepath, "rb") as f:
                assert f.read() == b"big-data" * 513

        await big_file.aclose()
    finally:
        UploadFile.spool_max_size = _copy_spool_max_size


def test_formdata():
    upload = UploadFile("filename", Headers())
    form = FormData([("a", "123"), ("a", "456"), ("b", upload)])
    assert "a" in form
    assert "A" not in form
    assert "c" not in form
    assert form["a"] == "456"
    assert form.get("a") == "456"
    assert form.get("nope", default=None) is None
    assert form.getlist("a") == ["123", "456"]
    assert list(form.keys()) == ["a", "b"]
    assert list(form.values()) == ["456", upload]
    assert list(form.items()) == [("a", "456"), ("b", upload)]
    assert len(form) == 2
    assert list(form) == ["a", "b"]
    assert dict(form) == {"a": "456", "b": upload}
    assert (
        repr(form)
        == "FormData([('a', '123'), ('a', '456'), ('b', " + repr(upload) + ")])"
    )
    assert FormData(form) == form
    assert FormData({"a": "123", "b": "789"}) == FormData([("a", "123"), ("b", "789")])


def test_mutable_multi_mapping():
    q: MutableMultiMapping[str, str] = MutableMultiMapping(
        [("a", "123"), ("a", "456"), ("b", "789")]
    )
    assert "a" in q
    assert "A" not in q
    assert "c" not in q
    assert q["a"] == "456"
    assert q.get("a") == "456"
    assert q.get("nope", default=None) is None
    assert q.getlist("a") == ["123", "456"]
    assert list(q.keys()) == ["a", "b"]
    assert list(q.values()) == ["456", "789"]
    assert list(q.items()) == [("a", "456"), ("b", "789")]
    assert len(q) == 2
    assert list(q) == ["a", "b"]
    assert dict(q) == {"a": "456", "b": "789"}
    assert str(q) == "MutableMultiMapping([('a', '123'), ('a', '456'), ('b', '789')])"
    assert repr(q) == "MutableMultiMapping([('a', '123'), ('a', '456'), ('b', '789')])"
    assert MutableMultiMapping({"a": "123", "b": "456"}) == MutableMultiMapping(
        [("a", "123"), ("b", "456")]
    )
    assert MutableMultiMapping({"a": "123", "b": "456"}) == MutableMultiMapping(
        [("a", "123"), ("b", "456")]
    )
    assert MutableMultiMapping({"a": "123", "b": "456"}) == MutableMultiMapping(
        {"b": "456", "a": "123"}
    )
    assert MutableMultiMapping() == MutableMultiMapping({})

    # NOTE: dict MUST NOT be a instance of MutableMultiMapping
    assert not isinstance({}, MutableMultiMapping)

    q = MutableMultiMapping([("a", "123"), ("a", "456")])
    assert MutableMultiMapping(q) == q

    q = MutableMultiMapping([("a", "123"), ("a", "456")])
    q["a"] = "789"
    assert q["a"] == "789"
    assert q.getlist("a") == ["789"]

    q = MutableMultiMapping([("a", "123"), ("a", "456")])
    del q["a"]
    assert q.get("a") is None
    assert q == MutableMultiMapping()

    q = MutableMultiMapping([("a", "123"), ("a", "456"), ("b", "789")])
    assert q.pop("a") == "456"
    assert q.get("a", None) is None
    assert q == MutableMultiMapping([("b", "789")])

    q = MutableMultiMapping([("a", "123"), ("a", "456"), ("b", "789")])
    item = q.popitem()
    assert q.get(item[0]) is None

    q = MutableMultiMapping([("a", "123"), ("a", "456"), ("b", "789")])
    assert q.poplist("a") == ["123", "456"]
    assert q.poplist("ab") == []
    assert q.get("a") is None
    assert q == MutableMultiMapping([("b", "789")])

    q = MutableMultiMapping([("a", "123"), ("a", "456"), ("b", "789")])
    q.clear()
    assert q.get("a") is None
    assert q == MutableMultiMapping([])

    q = MutableMultiMapping([("a", "123")])
    q.setlist("a", ["456", "789"])
    assert q.getlist("a") == ["456", "789"]
    q.setlist("b", [])
    assert "b" not in q
    q.setlist("a", [])
    assert "a" not in q

    q = MutableMultiMapping([("a", "123")])
    assert q.setdefault("a", "456") == "123"
    assert q.getlist("a") == ["123"]
    assert q.setdefault("b", "456") == "456"
    assert q.getlist("b") == ["456"]
    assert q == MutableMultiMapping([("a", "123"), ("b", "456")])

    q = MutableMultiMapping([("a", "123")])
    q.append("a", "456")
    assert q.getlist("a") == ["123", "456"]
    assert q == MutableMultiMapping([("a", "123"), ("a", "456")])

    q = MutableMultiMapping([("a", "123"), ("b", "456")])
    q.update({"a": "789"})
    assert q.getlist("a") == ["789"]
    assert q == MutableMultiMapping([("a", "789"), ("b", "456")])

    q = MutableMultiMapping([("a", "123"), ("b", "456")])
    q.update(q)
    assert q == MutableMultiMapping([("a", "123"), ("b", "456")])

    q = MutableMultiMapping([("a", "123"), ("a", "456")])
    q.update([("a", "123")])
    assert q.getlist("a") == ["123"]


def test_headers_set_cookie_and_http2_cookie():
    cookie1 = "a=1; Expires=Wed, 21 Oct 2015 07:28:00 GMT; Path=/"
    cookie2 = "b=2; Expires=Thu, 22 Oct 2015 07:28:00 GMT; HttpOnly"

    headers = Headers(
        [
            ("Set-Cookie", cookie1),
            ("Set-Cookie", cookie2),
            ("Cookie", "x=1"),
            ("Cookie", "y=2"),
            ("Vary", "Accept-Encoding"),
            ("Vary", "Cookie"),
        ]
    )
    assert headers["set-cookie"] == cookie2
    assert headers.getlist("Set-Cookie") == [cookie1, cookie2]
    assert headers["cookie"] == "x=1; y=2"
    assert headers.getlist("Cookie") == ["x=1; y=2"]
    assert headers["vary"] == "Accept-Encoding, Cookie"
    assert headers.multi_items() == [
        ("set-cookie", cookie1),
        ("set-cookie", cookie2),
        ("cookie", "x=1; y=2"),
        ("vary", "Accept-Encoding, Cookie"),
    ]
    assert "SET-COOKIE" in headers
    assert 123 not in headers

    # Copying preserves multi-value Set-Cookie.
    assert Headers(headers) == headers
    assert Headers(headers).getlist("set-cookie") == [cookie1, cookie2]
    assert headers != Headers([("Set-Cookie", cookie2)])
    # Non-Headers Mapping equality follows Mapping.__eq__ symmetrically (dict and UserDict).
    from collections import UserDict

    as_dict = {
        "set-cookie": cookie2,
        "cookie": "x=1; y=2",
        "vary": "Accept-Encoding, Cookie",
    }
    as_user_dict = UserDict(as_dict)
    assert headers == as_dict
    assert as_dict == headers
    assert headers == as_user_dict
    assert as_user_dict == headers
    assert Headers([("X-A", "1")]) == {"x-a": "1"}
    assert {"x-a": "1"} == Headers([("X-A", "1")])

    # MutableHeaders preserves Set-Cookie on copy, append, and update.
    mutable = MutableHeaders(headers)
    assert mutable.getlist("set-cookie") == [cookie1, cookie2]
    mutable.append("Set-Cookie", "c=3")
    mutable.append("Cookie", "z=3")
    mutable.append("Vary", "Origin")
    assert mutable.getlist("set-cookie") == [cookie1, cookie2, "c=3"]
    assert mutable["set-cookie"] == "c=3"
    assert mutable["cookie"] == "x=1; y=2; z=3"
    assert mutable["vary"] == "Accept-Encoding, Cookie, Origin"

    for bad in ("bad\r\n", "bad\n", "bad\0"):
        with pytest.raises(ValueError):
            mutable.append("Set-Cookie", bad)
        with pytest.raises(ValueError):
            mutable.append(bad, "value")

    updated = MutableHeaders({"x-keep": "1"})
    updated.update(mutable)
    assert updated.getlist("set-cookie") == [cookie1, cookie2, "c=3"]
    assert updated["x-keep"] == "1"

    assert mutable.pop("Set-Cookie") == "c=3"
    assert mutable.getlist("set-cookie") == []
    assert "set-cookie" not in mutable

    mutable.append("Set-Cookie", cookie1)
    mutable.append("Set-Cookie", cookie2)
    mutable["Set-Cookie"] = "only=1"
    assert mutable.getlist("set-cookie") == ["only=1"]

    del mutable["set-cookie"]
    assert "set-cookie" not in mutable
    mutable.clear()
    assert len(mutable) == 0
    assert mutable.multi_items() == []


def test_headers_third_party_multivalue_interop():
    from email.message import Message
    from wsgiref.headers import Headers as WsgirefHeaders

    import httpx
    from starlette.datastructures import Headers as StarletteHeaders

    from baize.datastructures import MultiMapping

    pairs = [
        ("Set-Cookie", "a=1; Path=/"),
        ("Set-Cookie", "b=2; HttpOnly"),
        ("Cookie", "x=1"),
        ("Cookie", "y=2"),
        ("Vary", "Accept-Encoding"),
        ("Vary", "Cookie"),
    ]
    wsgiref_headers = WsgirefHeaders(list(pairs))
    email_message = Message()
    for key, value in pairs:
        email_message.add_header(key, value)

    sources = [
        httpx.Headers(pairs),
        StarletteHeaders(
            raw=[(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in pairs]
        ),
        MultiMapping(pairs),
        wsgiref_headers,
        email_message,
        pairs,
    ]

    for source in sources:
        constructed = Headers(source)
        assert constructed.getlist("set-cookie") == ["a=1; Path=/", "b=2; HttpOnly"]
        assert constructed["set-cookie"] == "b=2; HttpOnly"
        assert constructed["vary"] == "Accept-Encoding, Cookie"
        if not isinstance(source, (httpx.Headers, StarletteHeaders)):
            assert constructed["cookie"] == "x=1; y=2"

        mutable = MutableHeaders([("Set-Cookie", "old=0"), ("X-Keep", "yes")])
        mutable.update(source)
        assert mutable.getlist("set-cookie") == ["a=1; Path=/", "b=2; HttpOnly"]
        assert mutable["x-keep"] == "yes"
        if isinstance(source, httpx.Headers):
            assert mutable["vary"] == "Accept-Encoding, Cookie"

    # MutableHeaders.update preserves single-value overwrite for non-Set-Cookie keys
    # (including case-colliding keys in dicts, lists, and stdlib header containers).
    for cl_source in (
        {"Content-Length": "999", "content-length": "3"},
        [("Content-Length", "999"), ("content-length", "3")],
        WsgirefHeaders([("Content-Length", "999"), ("content-length", "3")]),
    ):
        cl_headers = MutableHeaders()
        cl_headers.update(cl_source)
        assert cl_headers["content-length"] == "3"
        assert cl_headers.getlist("content-length") == ["3"]

    # Self-update preserves multi-value Set-Cookie without mutation errors.
    self_headers = MutableHeaders(pairs)
    self_headers.update(self_headers)
    assert self_headers.getlist("set-cookie") == ["a=1; Path=/", "b=2; HttpOnly"]

    # Duck-typed .keys() mapping still works in both Headers() and update().
    class KeysOnly:
        def keys(self):
            return ["X-Custom", "Set-Cookie"]

        def __getitem__(self, key):
            return {"X-Custom": "1", "Set-Cookie": "k=v"}[key]

    assert Headers(KeysOnly()) == {"x-custom": "1", "set-cookie": "k=v"}
    m = MutableHeaders()
    m.update(KeysOnly())
    assert m == {"x-custom": "1", "set-cookie": "k=v"}

    # Subclass __setitem__ validation/transformation is honored by append().
    class ValidatingHeaders(MutableHeaders):
        def __setitem__(self, key: str, value: str) -> None:
            if key.lower() == "x-test" or value == "bad=1":
                raise ValueError(f"rejected {key}={value}")
            super().__setitem__(key, value.strip())

    validated = ValidatingHeaders([("Set-Cookie", "a=1")])
    with pytest.raises(ValueError, match="rejected X-Test=value"):
        validated.append("X-Test", "value")
    with pytest.raises(ValueError, match="rejected Set-Cookie=bad=1"):
        validated.append("Set-Cookie", "bad=1")

    assert validated.getlist("set-cookie") == ["a=1"]
    validated.append("Set-Cookie", " b=2 ")
    assert validated.getlist("set-cookie") == ["a=1", "b=2"]
    validated.append("Vary", " Accept-Encoding ")
    validated.append("Vary", "Cookie")
    assert validated["vary"] == "Accept-Encoding, Cookie"


def test_headers_repr_is_opaque():
    secret_auth = "Bearer super-secret-token-123"
    secret_cookie = "session=secret-cookie-456"
    secret_set_cookie = "auth=secret-set-cookie-789; HttpOnly"
    for cls in (Headers, MutableHeaders):
        headers = cls(
            [
                ("Authorization", secret_auth),
                ("Cookie", secret_cookie),
                ("Set-Cookie", secret_set_cookie),
            ]
        )
        rendered = repr(headers)
        assert secret_auth not in rendered
        assert secret_cookie not in rendered
        assert secret_set_cookie not in rendered


def test_headers_subclass_read_hooks_never_readd_omitted_values():
    raw = [
        ("x-secret", "do-not-send"),
        ("x-token", "raw-token"),
        ("x-public", "ok"),
        ("set-cookie", "secret=1"),
        ("set-cookie", "theme=dark"),
    ]

    class KeepOnlyLastCookieItems(MutableHeaders):
        def items(self):
            return [
                (k, "REDACTED" if k == "x-token" else v)
                for k, v in super().items()
                if k != "x-secret"
            ]

    class RedactViaGetItem(MutableHeaders):
        def __getitem__(self, key: str) -> str:
            if key.lower() in ("x-token", "set-cookie"):
                return "REDACTED"
            return super().__getitem__(key)

    class ExcludeKeyViaIter(MutableHeaders):
        def __iter__(self):
            return (k for k in super().__iter__() if k != "x-secret")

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

    class DynamicSubclass(MutableHeaders):
        pass

    # 1. items() override is respected verbatim (secret=1 is NOT resurrected) in
    #    both Headers(...) copy and MutableHeaders.update(...).
    items_sub = KeepOnlyLastCookieItems(raw)
    copied = Headers(items_sub)
    assert "x-secret" not in copied
    assert copied["x-token"] == "REDACTED"
    assert copied.getlist("set-cookie") == ["theme=dark"]

    updated = MutableHeaders({"x-keep": "1"})
    updated.update(items_sub)
    assert "x-secret" not in updated
    assert updated["x-token"] == "REDACTED"
    assert updated["x-keep"] == "1"
    assert updated.getlist("set-cookie") == ["theme=dark"]

    # 2. __getitem__() override is never bypassed by raw multi_items/getlist.
    getitem_sub = RedactViaGetItem(raw)
    copied_get = Headers(getitem_sub)
    assert copied_get["x-token"] == "REDACTED"
    assert copied_get.getlist("set-cookie") == ["REDACTED"]

    updated_get = MutableHeaders()
    updated_get.update(getitem_sub)
    assert updated_get["x-token"] == "REDACTED"
    assert updated_get.getlist("set-cookie") == ["REDACTED"]

    # 3. __iter__() override drops excluded keys while keeping double Set-Cookie.
    iter_sub = ExcludeKeyViaIter(raw)
    copied_iter = Headers(iter_sub)
    assert "x-secret" not in copied_iter
    assert copied_iter.getlist("set-cookie") == ["secret=1", "theme=dark"]

    # 4. getlist() override drops secret cookie even when it is the LAST entry.
    secret_last = [
        ("x-secret", "do-not-send"),
        ("x-token", "raw-token"),
        ("set-cookie", "theme=dark"),
        ("set-cookie", "lang=en"),
        ("set-cookie", "secret=1"),
    ]
    getlist_sub = FilterViaGetlist(secret_last)
    copied_getlist = Headers(getlist_sub)
    assert "x-secret" not in copied_getlist
    assert copied_getlist["x-token"] == "REDACTED"
    assert copied_getlist.getlist("set-cookie") == ["theme=dark", "lang=en"]

    updated_getlist = MutableHeaders()
    updated_getlist.update(getlist_sub)
    assert "x-secret" not in updated_getlist
    assert updated_getlist["x-token"] == "REDACTED"
    assert updated_getlist.getlist("set-cookie") == ["theme=dark", "lang=en"]

    # 5. multi_items() override controls multi-value output explicitly.
    multi_sub = FilterViaMultiItems(secret_last)
    copied_multi = Headers(multi_sub)
    assert "x-secret" not in copied_multi
    assert copied_multi["x-token"] == "REDACTED"
    assert copied_multi.getlist("set-cookie") == ["theme=dark", "lang=en"]

    # 6. Instance-level items override on a dict-backed subclass is also respected.
    dyn = DynamicSubclass(raw)
    dyn.items = lambda: [("x-public", "ok"), ("set-cookie", "theme=dark")]  # type: ignore[method-assign]
    copied_dyn = Headers(dyn)
    assert copied_dyn.multi_items() == [
        ("x-public", "ok"),
        ("set-cookie", "theme=dark"),
    ]


def test_headers_subclass_append_contains_eq_and_clear():
    # 1. append() reads the public scalar lookup instead of raw _dict, so a
    #    subclass redacting a value in __getitem__ does not leak the raw value
    #    when appending.
    class RedactSecretValue(MutableHeaders):
        def __getitem__(self, key: str) -> str:
            val = super().__getitem__(key)
            return "REDACTED" if val == "secret" else val

    redacted = RedactSecretValue([("x-token", "secret"), ("x-public", "ok")])
    redacted.append("x-token", "extra")
    assert redacted["x-token"] == "REDACTED, extra"
    assert "secret" not in redacted["x-token"]
    redacted.append("cookie", "a=1")
    redacted.append("cookie", "b=2")
    assert redacted["cookie"] == "a=1; b=2"

    # Subclass hiding a key via KeyError in __getitem__: `in` is False and
    # append() does not join the hidden backing value.
    class HideSecretViaGetItem(MutableHeaders):
        def __getitem__(self, key: str) -> str:
            if key.lower() == "x-hidden" and super().__getitem__(key) == "secret":
                raise KeyError(key)
            return super().__getitem__(key)

    hidden = HideSecretViaGetItem([("x-hidden", "secret")])
    assert "x-hidden" not in hidden
    hidden.append("x-hidden", "public")
    assert "x-hidden" in hidden
    assert hidden["x-hidden"] == "public"

    # Subclass filtering Set-Cookie via getlist() does not resurrect filtered
    # cookies on append("set-cookie", ...).
    class FilterCookiesGetlist(MutableHeaders):
        def getlist(self, key: str):
            return [v for v in super().getlist(key) if "secret" not in v]

    filtered_cookies = FilterCookiesGetlist(
        [("set-cookie", "secret=1"), ("set-cookie", "theme=dark")]
    )
    filtered_cookies.append("set-cookie", "lang=en")
    assert filtered_cookies.getlist("set-cookie") == ["theme=dark", "lang=en"]

    # 2. __contains__ honors subclass __getitem__ virtual headers and safely
    #    returns False for non-str keys.
    class VirtualContentType(MutableHeaders):
        def __getitem__(self, key: str) -> str:
            if key.lower() == "content-type":
                return "application/vnd.custom"
            return super().__getitem__(key)

    vct = VirtualContentType()
    assert "content-type" in vct
    assert "Content-Type" in vct
    assert "x-missing" not in vct
    assert 123 not in vct
    vct.append("content-type", "charset=utf-8")
    assert vct["content-type"] == "application/vnd.custom"

    # 3. __eq__ compares visible headers for customized subclasses symmetrically
    #    while preserving duplicate-aware equality for standard Headers.
    class FilteredView(MutableHeaders):
        def items(self):
            return [
                (k, "REDACTED" if k == "x-token" else v)
                for k, v in super().items()
                if k != "x-secret"
            ]

    raw = [
        ("x-secret", "do-not-send"),
        ("x-token", "raw-token"),
        ("set-cookie", "secret=1"),
        ("set-cookie", "theme=dark"),
    ]
    plain = Headers(raw)
    sub = FilteredView(raw)
    copied = Headers(sub)
    assert sub != plain
    assert plain != sub
    assert sub == copied
    assert copied == sub
    assert sub == {"x-token": "REDACTED", "set-cookie": "theme=dark"}
    assert {"x-token": "REDACTED", "set-cookie": "theme=dark"} == sub
    assert Headers([("Set-Cookie", "a=1"), ("Set-Cookie", "b=2")]) != Headers(
        [("Set-Cookie", "b=2")]
    )

    # 4. MutableHeaders.clear() honors custom __delitem__ hooks on subclasses.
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

    mirrored = MirroredHeaders([("x-a", "1"), ("x-b", "2")])
    assert list(mirrored.items()) == [("x-a", "1"), ("x-b", "2")]
    mirrored.clear()
    assert mirrored._mirror == {}
    assert list(mirrored.items()) == []
    assert len(mirrored) == 0


def test_headers_third_party_subclass_filter_hooks():
    import httpx
    from starlette.datastructures import (
        Headers as StarletteHeaders,
        MutableHeaders as StarletteMutableHeaders,
    )

    from baize.asgi.responses import PlainTextResponse as ASGIPlainTextResponse
    from baize.datastructures import MultiMapping
    from baize.wsgi.responses import PlainTextResponse as WSGIPlainTextResponse

    raw = [
        ("X-Internal", "secret"),
        ("X-Public", "ok"),
        ("Set-Cookie", "secret=1; HttpOnly"),
        ("Set-Cookie", "theme=dark"),
    ]

    # 1. httpx.Headers subclass overriding items() to omit sensitive headers and
    #    cookies must NOT be bypassed via inherited multi_items().
    class FilteredHttpxHeaders(httpx.Headers):
        def items(self):
            return [
                (k, v)
                for k, v in super().items()
                if k.lower() not in ("x-internal", "set-cookie")
            ] + [("set-cookie", "theme=dark")]

    filtered_httpx = FilteredHttpxHeaders(raw)
    copied = Headers(filtered_httpx)
    assert "x-internal" not in copied
    assert copied["x-public"] == "ok"
    assert copied.getlist("set-cookie") == ["theme=dark"]

    updated = MutableHeaders({"x-keep": "yes"})
    updated.update(filtered_httpx)
    assert "x-internal" not in updated
    assert updated["x-public"] == "ok"
    assert updated["x-keep"] == "yes"
    assert updated.getlist("set-cookie") == ["theme=dark"]

    asgi_resp = ASGIPlainTextResponse("ok", headers=filtered_httpx)
    assert all(k != b"x-internal" for k, _ in asgi_resp.list_headers(as_bytes=True))
    assert [
        v for k, v in asgi_resp.list_headers(as_bytes=True) if k == b"set-cookie"
    ] == [b"theme=dark"]

    asgi_direct = ASGIPlainTextResponse("ok")
    asgi_direct.headers = filtered_httpx  # type: ignore[assignment]
    assert all(k != b"x-internal" for k, _ in asgi_direct.list_headers(as_bytes=True))
    assert [
        v for k, v in asgi_direct.list_headers(as_bytes=True) if k == b"set-cookie"
    ] == [b"theme=dark"]

    wsgi_resp = WSGIPlainTextResponse("ok", headers=filtered_httpx)
    assert all(
        k.lower() != "x-internal" for k, _ in wsgi_resp.list_headers(as_bytes=False)
    )
    assert [
        v
        for k, v in wsgi_resp.list_headers(as_bytes=False)
        if k.lower() == "set-cookie"
    ] == ["theme=dark"]

    wsgi_direct = WSGIPlainTextResponse("ok")
    wsgi_direct.headers = filtered_httpx  # type: ignore[assignment]
    assert all(
        k.lower() != "x-internal" for k, _ in wsgi_direct.list_headers(as_bytes=False)
    )

    # 2. httpx.Headers subclass overriding __iter__() omits filtered keys while
    #    keeping repeated Set-Cookie for retained keys via get_list().
    class IterFilteredHttpxHeaders(httpx.Headers):
        def __iter__(self):
            return (k for k in super().__iter__() if k.lower() != "x-internal")

    iter_httpx = IterFilteredHttpxHeaders(raw)
    copied_iter = Headers(iter_httpx)
    assert "x-internal" not in copied_iter
    assert copied_iter["x-public"] == "ok"
    assert copied_iter.getlist("set-cookie") == ["secret=1; HttpOnly", "theme=dark"]

    # 3. httpx.Headers subclass overriding __getitem__() redacts values without
    #    being bypassed by multi_items() / items() / get_list().
    class RedactedHttpxHeaders(httpx.Headers):
        def __getitem__(self, key: str) -> str:
            if key.lower() == "x-internal":
                return "REDACTED"
            return super().__getitem__(key)

    redacted_httpx = RedactedHttpxHeaders(
        [("X-Internal", "secret"), ("X-Public", "ok")]
    )
    assert Headers(redacted_httpx)["x-internal"] == "REDACTED"
    mh_redacted = MutableHeaders()
    mh_redacted.update(redacted_httpx)
    assert mh_redacted["x-internal"] == "REDACTED"

    # 4. httpx.Headers subclass explicitly overriding multi_items() supplies its
    #    own trusted multi-value view (respected by Headers() and update()).
    class FilteredMultiItemsHttpx(httpx.Headers):
        def multi_items(self):
            return [
                (k, v) for k, v in super().multi_items() if k.lower() != "x-internal"
            ]

    multi_httpx = FilteredMultiItemsHttpx(raw)
    copied_multi = Headers(multi_httpx)
    assert "x-internal" not in copied_multi
    assert copied_multi.getlist("set-cookie") == ["secret=1; HttpOnly", "theme=dark"]
    mh_multi = MutableHeaders()
    mh_multi.update(multi_httpx)
    assert "x-internal" not in mh_multi
    assert mh_multi.getlist("set-cookie") == ["secret=1; HttpOnly", "theme=dark"]

    # 5. Native httpx.Headers, read-unmodified httpx.Headers subclass, and
    #    Starlette Headers/MutableHeaders continue to preserve repeated Set-Cookie.
    class UnmodifiedHttpxSub(httpx.Headers):
        def tag(self) -> str:
            return "unmodified"

    starlette_raw = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in raw]
    for native in (
        httpx.Headers(raw),
        UnmodifiedHttpxSub(raw),
        StarletteHeaders(raw=starlette_raw),
        StarletteMutableHeaders(raw=list(starlette_raw)),
    ):
        assert Headers(native).getlist("set-cookie") == [
            "secret=1; HttpOnly",
            "theme=dark",
        ]

    # 6. Starlette Headers & MultiMapping subclasses overriding read hooks are
    #    also respected.
    class FilteredStarletteHeaders(StarletteHeaders):
        def items(self):
            return [(k, v) for k, v in super().items() if k.lower() != "x-internal"]

    class RedactedStarletteHeaders(StarletteHeaders):
        def __getitem__(self, key: str) -> str:
            if key.lower() == "x-internal":
                return "REDACTED"
            return super().__getitem__(key)

    class FilteredMultiMapping(MultiMapping[str, str]):
        def items(self):
            return [(k, v) for k, v in super().items() if k.lower() != "x-internal"]

    f_star = FilteredStarletteHeaders(raw=starlette_raw)
    assert "x-internal" not in Headers(f_star)
    assert Headers(f_star).getlist("set-cookie") == [
        "secret=1; HttpOnly",
        "theme=dark",
    ]
    r_star = RedactedStarletteHeaders(raw=starlette_raw)
    assert Headers(r_star)["x-internal"] == "REDACTED"
    assert Headers(r_star).getlist("set-cookie") == ["secret=1; HttpOnly"]

    f_mm = FilteredMultiMapping(raw)
    assert "x-internal" not in Headers(f_mm)
    assert Headers(f_mm)["x-public"] == "ok"

    # 7. Werkzeug-style non-Mapping multivalue header container: native keeps
    #    repeated Set-Cookie; subclasses overriding items() or __iter__() filter.
    class WerkzeugLikeHeaders:
        def __init__(self, pairs):
            self._list = list(pairs)

        def items(self):
            return iter(self._list)

        def __iter__(self):
            return iter(self._list)

        def keys(self):
            return (k for k, _ in self._list)

        def __getitem__(self, key: str) -> str:
            for k, v in self._list:
                if k.lower() == key.lower():
                    return v
            raise KeyError(key)

        def getlist(self, key: str):
            return [v for k, v in self._list if k.lower() == key.lower()]

    class FilteredWerkzeugItems(WerkzeugLikeHeaders):
        def items(self):
            return ((k, v) for k, v in super().items() if k.lower() != "x-internal")

    class FilteredWerkzeugIter(WerkzeugLikeHeaders):
        def __iter__(self):
            return ((k, v) for k, v in super().__iter__() if k.lower() != "x-internal")

    assert Headers(WerkzeugLikeHeaders(raw)).getlist("set-cookie") == [
        "secret=1; HttpOnly",
        "theme=dark",
    ]
    assert "x-internal" not in Headers(FilteredWerkzeugItems(raw))
    assert Headers(FilteredWerkzeugItems(raw)).getlist("set-cookie") == [
        "secret=1; HttpOnly",
        "theme=dark",
    ]
    assert "x-internal" not in Headers(FilteredWerkzeugIter(raw))
    assert Headers(FilteredWerkzeugIter(raw)).getlist("set-cookie") == [
        "secret=1; HttpOnly",
        "theme=dark",
    ]


def test_headers_inherited_items_starlette_update_and_getlist_append():
    import httpx
    from starlette.datastructures import (
        Headers as StarletteHeaders,
        MutableHeaders as StarletteMutableHeaders,
    )

    from baize.asgi.responses import PlainTextResponse as ASGIPlainTextResponse
    from baize.wsgi.responses import PlainTextResponse as WSGIPlainTextResponse

    # 1. Grandchild overriding __iter__() must not bypass inherited items() /
    #    multi_items() / keys() filters.
    class Filter(MutableHeaders):
        def items(self):
            return [(k, v) for k, v in super().items() if k.lower() != "x-internal"]

    class OrderedFilter(Filter):
        def __iter__(self):
            return iter(sorted(super().__iter__()))

    ordered = OrderedFilter(
        [("X-Z", "2"), ("X-Internal", "secret"), ("X-Public", "ok"), ("X-A", "1")]
    )
    assert Headers(ordered).multi_items() == [
        ("x-a", "1"),
        ("x-public", "ok"),
        ("x-z", "2"),
    ]
    mh_ordered = MutableHeaders()
    mh_ordered.update(ordered)
    assert mh_ordered.multi_items() == [
        ("x-a", "1"),
        ("x-public", "ok"),
        ("x-z", "2"),
    ]
    assert all(
        k != b"x-internal"
        for k, _ in ASGIPlainTextResponse("ok", headers=ordered).list_headers(
            as_bytes=True
        )
    )
    assert all(
        k.lower() != "x-internal"
        for k, _ in WSGIPlainTextResponse("ok", headers=ordered).list_headers(
            as_bytes=False
        )
    )

    class FilterMulti(MutableHeaders):
        def multi_items(self):
            return [
                (k, v) for k, v in super().multi_items() if k.lower() != "x-internal"
            ]

    class OrderedFilterMulti(FilterMulti):
        def __iter__(self):
            return iter(sorted(super().__iter__()))

    assert Headers(
        OrderedFilterMulti(
            [
                ("X-Internal", "secret"),
                ("X-Public", "ok"),
                ("Set-Cookie", "a=1"),
                ("Set-Cookie", "b=2"),
            ]
        )
    ).multi_items() == [
        ("x-public", "ok"),
        ("set-cookie", "a=1"),
        ("set-cookie", "b=2"),
    ]

    class FilterKeys(MutableHeaders):
        def keys(self):
            return [k for k in super().keys() if k.lower() != "x-internal"]

    class OrderedFilterKeys(FilterKeys):
        def __iter__(self):
            return iter(sorted(super().__iter__()))

    assert Headers(
        OrderedFilterKeys(
            [
                ("X-Z", "2"),
                ("X-Internal", "secret"),
                ("X-A", "1"),
                ("Set-Cookie", "a=1"),
                ("Set-Cookie", "b=2"),
            ]
        )
    ).multi_items() == [
        ("set-cookie", "a=1"),
        ("set-cookie", "b=2"),
        ("x-a", "1"),
        ("x-z", "2"),
    ]

    class ChildItemsOverMulti(FilterMulti):
        def items(self):
            return [(k, v) for k, v in super().items() if k != "x-drop"]

    assert "x-drop" not in Headers(
        ChildItemsOverMulti([("X-Drop", "1"), ("X-Keep", "2")])
    )

    class ChildMultiOverItems(Filter):
        def multi_items(self):
            return [
                (k, v) for k, v in super().multi_items() if k.lower() != "x-internal"
            ]

    assert Headers(
        ChildMultiOverItems(
            [("X-Internal", "secret"), ("Set-Cookie", "a=1"), ("Set-Cookie", "b=2")]
        )
    ).getlist("set-cookie") == ["a=1", "b=2"]

    class FilterHttpx(httpx.Headers):
        def items(self):
            return [(k, v) for k, v in super().items() if k.lower() != "x-internal"]

    class OrderedFilterHttpx(FilterHttpx):
        def __iter__(self):
            return iter(sorted(super().__iter__()))

    assert "x-internal" not in Headers(
        OrderedFilterHttpx([("X-Internal", "secret"), ("X-Public", "ok")])
    )

    # 2. MutableHeaders.update() preserves StarletteHeaders / Mapping scalar lookup
    #    for non-Set-Cookie headers while preserving multi-value Set-Cookie and
    #    staying compatible with explicit filtering subclasses.
    starlette_raw = [
        (b"cache-control", b"no-store"),
        (b"cache-control", b"max-age=60"),
        (b"set-cookie", b"a=1"),
        (b"set-cookie", b"b=2"),
    ]
    for source in (
        StarletteHeaders(raw=starlette_raw),
        StarletteMutableHeaders(raw=list(starlette_raw)),
    ):
        assert source["cache-control"] == "no-store"
        mh = MutableHeaders()
        mh.update(source)
        assert mh["cache-control"] == "no-store"
        assert mh.getlist("set-cookie") == ["a=1", "b=2"]

    class IterFilteredStarlette(StarletteHeaders):
        def __iter__(self):
            return (k for k in super().__iter__() if k.lower() != "x-internal")

    sh_iter = IterFilteredStarlette(raw=[(b"x-internal", b"secret"), *starlette_raw])
    mh_iter = MutableHeaders()
    mh_iter.update(sh_iter)
    assert "x-internal" not in mh_iter
    assert mh_iter["cache-control"] == "no-store"
    assert mh_iter.getlist("set-cookie") == ["a=1", "b=2"]

    class RedactedStarlette(StarletteHeaders):
        def __getitem__(self, key: str) -> str:
            if key.lower() == "x-token":
                return "REDACTED"
            return super().__getitem__(key)

    sh_redacted = RedactedStarlette(raw=[(b"x-token", b"raw"), *starlette_raw])
    mh_redacted = MutableHeaders()
    mh_redacted.update(sh_redacted)
    assert mh_redacted["x-token"] == "REDACTED"
    assert mh_redacted["cache-control"] == "no-store"

    class FilteredItemsStarlette(StarletteHeaders):
        def items(self):
            return [
                (k, "REDACTED" if k.lower() == "x-token" else v)
                for k, v in super().items()
                if k.lower() != "x-internal"
            ]

    sh_items = FilteredItemsStarlette(
        raw=[(b"x-internal", b"secret"), (b"x-token", b"raw"), *starlette_raw]
    )
    mh_items = MutableHeaders()
    mh_items.update(sh_items)
    assert "x-internal" not in mh_items
    assert mh_items["x-token"] == "REDACTED"

    # 3. MutableHeaders.append("set-cookie", ...) preserves raw backing storage so
    #    read-side getlist() transforms are not double-applied and filtered cookies
    #    are never resurrected.
    class PrefixCookies(MutableHeaders):
        def getlist(self, key: str):
            values = super().getlist(key)
            if key.lower() == "set-cookie":
                return [f"tenant_{v}" for v in values]
            return values

    prefixed = PrefixCookies([("Set-Cookie", "session=abc")])
    prefixed.append("Set-Cookie", "other=1")
    prefixed.append("Set-Cookie", "third=3")
    expected_prefixed = ["tenant_session=abc", "tenant_other=1", "tenant_third=3"]
    assert prefixed.getlist("Set-Cookie") == expected_prefixed
    assert Headers(prefixed).getlist("set-cookie") == expected_prefixed
    mh_prefixed = MutableHeaders()
    mh_prefixed.update(prefixed)
    assert mh_prefixed.getlist("set-cookie") == expected_prefixed
    assert [
        v
        for k, v in ASGIPlainTextResponse("ok", headers=prefixed).list_headers(
            as_bytes=True
        )
        if k == b"set-cookie"
    ] == [v.encode("latin-1") for v in expected_prefixed]

    class FilterAndPrefixCookies(MutableHeaders):
        def getlist(self, key: str):
            values = super().getlist(key)
            if key.lower() == "set-cookie":
                return [f"tenant_{v}" for v in values if "secret" not in v]
            return values

    filtered_prefixed = FilterAndPrefixCookies(
        [("Set-Cookie", "secret=1"), ("Set-Cookie", "session=abc")]
    )
    filtered_prefixed.append("Set-Cookie", "other=1")
    assert filtered_prefixed.getlist("Set-Cookie") == [
        "tenant_session=abc",
        "tenant_other=1",
    ]
    assert Headers(filtered_prefixed).getlist("set-cookie") == [
        "tenant_session=abc",
        "tenant_other=1",
    ]
    assert [
        v
        for k, v in WSGIPlainTextResponse("ok", headers=filtered_prefixed).list_headers(
            as_bytes=False
        )
        if k.lower() == "set-cookie"
    ] == ["tenant_session=abc", "tenant_other=1"]

    class FilterOnlyCookies(MutableHeaders):
        def getlist(self, key: str):
            return [v for v in super().getlist(key) if "secret" not in v]

    only_secret = FilterOnlyCookies([("Set-Cookie", "secret=1")])
    only_secret.append("Set-Cookie", "public=1")
    assert only_secret.getlist("set-cookie") == ["public=1"]
    assert Headers(only_secret).getlist("set-cookie") == ["public=1"]

    class VirtualCookie(MutableHeaders):
        def getlist(self, key: str):
            if key.lower() == "set-cookie":
                return ["virtual=1", *super().getlist(key)]
            return super().getlist(key)

    virtual = VirtualCookie()
    virtual.append("Set-Cookie", "other=1")
    assert virtual.getlist("set-cookie") == ["virtual=1", "other=1"]

    class HideSecretCookieViaGetItem(MutableHeaders):
        def __getitem__(self, key: str) -> str:
            if key.lower() == "set-cookie" and super().__getitem__(key) == "secret=1":
                raise KeyError(key)
            return super().__getitem__(key)

    hidden_cookie = HideSecretCookieViaGetItem([("Set-Cookie", "secret=1")])
    assert "set-cookie" not in hidden_cookie
    hidden_cookie.append("Set-Cookie", "public=1")
    assert hidden_cookie["set-cookie"] == "public=1"
    assert hidden_cookie.getlist("set-cookie") == ["public=1"]
