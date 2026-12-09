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
    c1 = "a=1; Expires=Wed, 21 Oct 2015 07:28:00 GMT; Path=/"
    c2 = "b=2; Expires=Thu, 22 Oct 2015 07:28:00 GMT; HttpOnly"

    headers = Headers(
        [
            ("Set-Cookie", c1),
            ("Set-Cookie", c2),
            ("Cookie", "k1=v1"),
            ("Cookie", "k2=v2"),
            ("Accept", "text/html"),
            ("Accept", "application/json"),
        ]
    )
    assert headers["set-cookie"] == c2
    assert headers.getlist("Set-Cookie") == [c1, c2]
    assert headers.getlist("Missing") == []
    assert headers["cookie"] == "k1=v1; k2=v2"
    assert headers["accept"] == "text/html, application/json"
    assert headers.multi_items() == [
        ("set-cookie", c1),
        ("set-cookie", c2),
        ("cookie", "k1=v1; k2=v2"),
        ("accept", "text/html, application/json"),
    ]
    assert headers == Headers(headers)
    assert headers != Headers([("Set-Cookie", c2)])
    assert c1 not in repr(headers)

    mh = MutableHeaders(headers)
    mh.append("Set-Cookie", "c=3")
    mh.append("Cookie", "k3=v3")
    mh.append("Accept", "*/*")
    assert mh.getlist("set-cookie") == [c1, c2, "c=3"]
    assert mh["cookie"] == "k1=v1; k2=v2; k3=v3"
    assert mh["accept"] == "text/html, application/json, */*"

    mh.update([("Set-Cookie", "x=1"), ("Set-Cookie", "y=2")], **{"X-New": "1"})
    assert mh.getlist("set-cookie") == ["x=1", "y=2"]
    assert mh["x-new"] == "1"

    mh["Set-Cookie"] = "only=1"
    assert mh.getlist("set-cookie") == ["only=1"]
    del mh["set-cookie"]
    assert "set-cookie" not in mh


def test_headers_third_party_multivalue_interop():
    from email.message import Message
    from wsgiref.headers import Headers as WsgirefHeaders

    import httpx
    from starlette.datastructures import (
        Headers as StarletteHeaders,
        MutableHeaders as StarletteMutableHeaders,
    )

    from baize.datastructures import MultiMapping

    c1, c2 = "a=1; Path=/", "b=2; HttpOnly"
    raw_pairs = [
        ("Set-Cookie", c1),
        ("Set-Cookie", c2),
        ("Cache-Control", "no-store"),
        ("Cache-Control", "max-age=60"),
    ]

    hx = httpx.Headers(raw_pairs)
    st = StarletteHeaders(raw=[(k.lower().encode(), v.encode()) for k, v in raw_pairs])
    stm = StarletteMutableHeaders(
        raw=[(k.lower().encode(), v.encode()) for k, v in raw_pairs]
    )
    mm = MultiMapping(raw_pairs)
    wh = WsgirefHeaders(list(raw_pairs))
    msg = Message()
    for k, v in raw_pairs:
        msg[k] = v

    for source in (hx, st, stm, mm, wh, msg):
        assert Headers(source).getlist("set-cookie") == [c1, c2]

    mh = MutableHeaders()
    mh.update(st)
    assert mh.getlist("set-cookie") == [c1, c2]
    assert mh["cache-control"] == "no-store"

    mh_hx = MutableHeaders()
    mh_hx.update(hx)
    assert mh_hx.getlist("set-cookie") == [c1, c2]
    assert mh_hx["cache-control"] == "no-store, max-age=60"

    class KeysOnly:
        def __init__(self, data):
            self._data = data

        def keys(self):
            return self._data.keys()

        def __getitem__(self, key):
            return self._data[key]

    assert Headers(KeysOnly({"X-One": "1"})) == Headers({"x-one": "1"})


def test_headers_subclass_filters_never_leak():
    import httpx
    from starlette.datastructures import Headers as StarletteHeaders

    c1, c2 = "a=1", "b=2"
    base_pairs = [
        ("Authorization", "Bearer secret"),
        ("X-Public", "ok"),
        ("Set-Cookie", c1),
        ("Set-Cookie", c2),
    ]

    class FilterItems(MutableHeaders):
        def items(self):
            return [
                (k, v)
                for k, v in super().items()
                if k not in ("authorization", "set-cookie")
            ]

    class OrderedFilterItems(FilterItems):
        def __iter__(self):
            return reversed(list(super().__iter__()))

    class FilterIter(MutableHeaders):
        def __iter__(self):
            return (k for k in super().__iter__() if k != "authorization")

    class FilterKeys(MutableHeaders):
        def keys(self):
            return [k for k in super().keys() if k != "authorization"]

    class RedactGetItem(MutableHeaders):
        def __getitem__(self, key):
            if key.lower() == "authorization":
                return "<redacted>"
            return super().__getitem__(key)

    class HideGetItem(MutableHeaders):
        def __getitem__(self, key):
            if key.lower() == "authorization":
                raise KeyError(key)
            return super().__getitem__(key)

    class FilterGetlist(MutableHeaders):
        def getlist(self, key):
            return [] if key.lower() == "set-cookie" else super().getlist(key)

    class FilterMulti(MutableHeaders):
        def multi_items(self):
            return [(k, v) for k, v in super().multi_items() if k != "authorization"]

    class ChildItemsOverMulti(FilterMulti):
        def items(self):
            return [(k, v) for k, v in super().items() if k != "x-public"]

    for cls in (FilterItems, OrderedFilterItems):
        sub = cls(base_pairs)
        assert "authorization" not in Headers(sub)
        assert "set-cookie" not in Headers(sub)
        assert Headers(sub)["x-public"] == "ok"
        assert sub == Headers({"x-public": "ok"})

    for cls in (FilterIter, FilterKeys):
        sub = cls(base_pairs)
        assert "authorization" not in Headers(sub)
        assert Headers(sub).getlist("set-cookie") == [c1, c2]

    redacted = RedactGetItem(base_pairs)
    assert Headers(redacted)["authorization"] == "<redacted>"
    assert "authorization" not in HideGetItem(base_pairs)

    fg = FilterGetlist(base_pairs)
    assert Headers(fg).getlist("set-cookie") == []
    fg.append("Set-Cookie", "new=3")
    assert fg._dict["set-cookie"] == ["new=3"]

    assert "authorization" not in Headers(FilterMulti(base_pairs))
    assert "x-public" not in Headers(ChildItemsOverMulti(base_pairs))

    # Third-party container subclasses overriding items / multi_items / __iter__ / __getitem__.
    class FilteredHttpxItems(httpx.Headers):
        def items(self):
            return [(k, v) for k, v in super().items() if k != "authorization"]

    class OrderedFilteredHttpx(FilteredHttpxItems):
        def __iter__(self):
            return reversed(list(super().__iter__()))

    class FilteredHttpxMulti(httpx.Headers):
        def multi_items(self):
            return [(k, v) for k, v in super().multi_items() if k != "authorization"]

    class IterFilteredHttpx(httpx.Headers):
        def __iter__(self):
            return (k for k in super().__iter__() if k != "authorization")

    class RedactedHttpx(httpx.Headers):
        def __getitem__(self, key):
            return (
                "<redacted>"
                if key.lower() == "authorization"
                else super().__getitem__(key)
            )

    class IterFilteredStarlette(StarletteHeaders):
        def __iter__(self):
            return (k for k in super().__iter__() if k != "authorization")

    class RedactedStarlette(StarletteHeaders):
        def __getitem__(self, key):
            return (
                "<redacted>"
                if key.lower() == "authorization"
                else super().__getitem__(key)
            )

    class WerkzeugLike:
        def __init__(self, pairs):
            self._pairs = list(pairs)

        def keys(self):
            return [k for k, _ in self._pairs]

        def items(self):
            return list(self._pairs)

        def __iter__(self):
            return iter(self._pairs)

        def __getitem__(self, key):
            return self.getlist(key)[0]

        def getlist(self, key):
            return [v for k, v in self._pairs if k.lower() == key.lower()]

    class FilteredWerkzeugIter(WerkzeugLike):
        def __iter__(self):
            return (
                pair
                for pair in super().__iter__()
                if pair[0].lower() != "authorization"
            )

    class FilteredWerkzeugIterAndGetItem(FilteredWerkzeugIter):
        def __getitem__(self, key):
            return "custom" if key.lower() == "x-other" else super().__getitem__(key)

    for src in (
        FilteredHttpxItems(base_pairs),
        OrderedFilteredHttpx(base_pairs),
        FilteredHttpxMulti(base_pairs),
        IterFilteredHttpx(base_pairs),
        IterFilteredStarlette(
            raw=[(k.lower().encode(), v.encode()) for k, v in base_pairs]
        ),
        FilteredWerkzeugIter(base_pairs),
        FilteredWerkzeugIterAndGetItem(base_pairs),
    ):
        copied = Headers(src)
        assert "authorization" not in copied
        assert copied["x-public"] == "ok"
        mh = MutableHeaders()
        mh.update(src)
        assert "authorization" not in mh

    assert Headers(IterFilteredHttpx(base_pairs)).getlist("set-cookie") == [c1, c2]
    assert Headers(FilteredHttpxMulti(base_pairs)).getlist("set-cookie") == [c1, c2]
    assert Headers(RedactedHttpx(base_pairs))["authorization"] == "<redacted>"
    assert (
        Headers(
            RedactedStarlette(
                raw=[(k.lower().encode(), v.encode()) for k, v in base_pairs]
            )
        )["authorization"]
        == "<redacted>"
    )
