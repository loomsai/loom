"""The Python SDK identifies itself, never holds the credential
where a repr can see it, parses `Retry-After` as seconds or an HTTP-date, and
hands back response metadata. Server-free: httpx.MockTransport."""

from __future__ import annotations

import ast
import asyncio
import json
import logging
import re
import string
import sys
import time
import traceback
import uuid
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from pathlib import Path
from typing import Any

import hpack
import httpcore
import httpx
import hyperframe.frame
import loom
import pytest
from loom import Agent, CallResult
from loom._address import server_shown
from loom._logging import is_header_name
from loom.errors import (
    INVALID_RESPONSE_CODE,
    NETWORK_ERROR_CODE,
    BackendUnavailable,
    LoomError,
    NotFound,
    Overloaded,
    RateLimited,
)
from loom.reference_client import ReferenceClient
from loom.transport import (
    SDK_IDENT,
    Transport,
    check_header_value,
    parse_retry_after,
    retry_after_from,
    unreachable_error,
)

SDK_ROOT = Path(__file__).resolve().parents[2] / "sdk" / "python"


def _mock(t: Transport, handler: Any) -> None:
    t._client = httpx.AsyncClient(base_url=t.base_url, transport=httpx.MockTransport(handler))


@pytest.fixture
def sleeps(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    import loom.transport as tmod

    out: list[float] = []

    async def _sleep(s: float) -> None:
        out.append(s)

    monkeypatch.setattr(tmod.asyncio, "sleep", _sleep)
    return out


# ---- Retry-After parsing -------------------------------------------------


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("2", 2.0),
        (" 0.5 ", 0.5),
        ("0", 0.0),
        ("-3", 0.0),
        ("", None),
        (None, None),
        ("soon", None),
        ("nan", None),
        ("inf", None),
    ],
)
def test_parse_retry_after_numbers_and_garbage(value: str | None, expected: float | None) -> None:
    assert parse_retry_after(value) == expected


def test_parse_retry_after_http_date_is_measured_from_now() -> None:
    now = datetime(2026, 10, 21, 7, 28, 0, tzinfo=UTC)
    header = format_datetime(now + timedelta(seconds=90), usegmt=True)
    assert parse_retry_after(header, now=now.timestamp()) == 90.0
    past = format_datetime(now - timedelta(minutes=5), usegmt=True)
    assert parse_retry_after(past, now=now.timestamp()) == 0.0


@pytest.mark.parametrize("tz", ["America/Los_Angeles", "Asia/Kolkata", "UTC"])
def test_a_zoneless_http_date_is_read_as_utc(monkeypatch: pytest.MonkeyPatch, tz: str) -> None:
    import time

    monkeypatch.setenv("TZ", tz)
    time.tzset()
    try:
        now = datetime(2026, 10, 21, 7, 28, 0, tzinfo=UTC).timestamp()
        assert parse_retry_after("Wed Oct 21 07:29:30 2026", now=now) == 90.0  # asctime
        assert parse_retry_after("Wed, 21 Oct 2026 07:29:30 -0000", now=now) == 90.0
    finally:
        monkeypatch.undo()
        time.tzset()


def test_repr_and_errors_never_show_url_userinfo() -> None:
    with pytest.raises(LoomError) as refused:
        Transport("https://svc:" + "hunter2pass@loom.example")
    assert not any(part in str(refused.value) for part in ("svc", "hunter2pass"))
    t = Transport("https://loom.example?key=hunter2pass")
    assert "hunter2pass" not in repr(t) and "https://loom.example" in repr(t)
    assert t.base_url == "https://loom.example?key=hunter2pass"  # the client still uses it


async def test_an_unreachable_error_never_shows_url_userinfo() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    t = Transport("https://loom.example?key=hunter2pass", retry={"max_attempts": 1})
    _mock(t, handler)
    with pytest.raises(BackendUnavailable) as info:
        await t.post("/v1/memory.get", {})
    await t.close()
    assert str(info.value).startswith("cannot reach https://loom.example: ConnectError")
    assert "hunter2pass" not in str(info.value)


# ---- the server address in a text ----------------------------------------

# A server address with a `user:password@`, a query and a fragment, and what a text
# shows of it.
_ADDRESS = "https://ci:made-up@loom.example/base?key=word#frag"
_SHOWN = "https://loom.example/base"
# The same address without its `user:password@`: one a transport is built on.
_TAKEN = "https://loom.example/base?key=word#frag"

# The names the SDK reads a server address under.
_ADDRESS_NAMES = frozenset({"server", "base_url", "_base_url"})


def _shows_the_address_alone(text: str) -> bool:
    """Whether `text` names the server as `_SHOWN` and holds nothing else of `_ADDRESS`."""
    marks = ("ci:", "made-up", "@", "key=word", "frag")
    return _SHOWN in text and not any(mark in text for mark in marks)


def _reads_an_address(value: ast.expr, names: frozenset[str] = _ADDRESS_NAMES) -> bool:
    """A bare name, an attribute or a string key that is one of `names`: by default the
    names the SDK reads a server address under."""
    if isinstance(value, ast.Name):
        return value.id in names
    if isinstance(value, ast.Attribute):
        return value.attr in names
    if isinstance(value, ast.Subscript) and isinstance(value.slice, ast.Constant):
        return value.slice.value in names
    return False


def _builds_an_address(parts: list[ast.expr], at: int) -> bool:
    """The part at `at` opens the f-string and `/` follows it: the address of a route."""
    after = parts[1] if len(parts) > 1 else None
    return at == 0 and isinstance(after, ast.Constant) and str(after.value).startswith("/")


def test_every_text_of_the_sdk_shows_a_server_address_through_the_one_rule() -> None:
    """An f-string of the SDK that formats a value read under the name `server`,
    `base_url` or `_base_url` builds the address of a route: the value opens the
    f-string and `/` follows. A text shows the address through `server_shown`.

    Fails when a message, a repr or a printed line formats a server address as given,
    and names its `module:line`. Not seen here, and held by the cases of each text: an
    address read under another name, one passed through a call, a text joined without
    an f-string, and a text that opens with the address and a `/`, whatever follows
    the route."""
    texts = []
    for module in sorted((SDK_ROOT / "loom").rglob("*.py")):
        for node in ast.walk(ast.parse(module.read_text(encoding="utf-8"))):
            if not isinstance(node, ast.JoinedStr):
                continue
            texts += [
                f"{module.relative_to(SDK_ROOT / 'loom')}:{part.value.lineno}"
                for at, part in enumerate(node.values)
                if isinstance(part, ast.FormattedValue)
                and _reads_an_address(part.value)
                and not _builds_an_address(node.values, at)
            ]
    assert texts == []


def test_a_repr_shows_the_server_address_without_credential_query_or_fragment() -> None:
    """Fails when the repr holds a part of the address beyond scheme, host, port and path,
    or when `base_url` is no longer the address as given."""
    t = Transport(_TAKEN)
    assert f"base_url={_SHOWN!r}" in repr(t) and _shows_the_address_alone(repr(t))
    assert t.base_url == _TAKEN


async def test_a_route_that_is_no_path_is_refused_naming_the_server_address_alone() -> None:
    """Fails when the refusal of a route that is not a path on the server holds the
    address's `user:password@`, query or fragment, or when a request is sent."""
    sent: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(req)
        return httpx.Response(200, json={})

    t = Transport(_TAKEN)
    _mock(t, handler)
    with pytest.raises(ValueError) as asked:
        await t.request("GET", "//elsewhere.example/x")
    assert str(asked.value) == f"not a path on {_SHOWN}: '//elsewhere.example/x'"
    with pytest.raises(ValueError) as streamed:
        async with t.stream("v1/x", json={}):
            pass
    assert str(streamed.value) == f"not a path on {_SHOWN}: 'v1/x'"
    await t.close()
    assert sent == []


@pytest.mark.parametrize(
    "path",
    ["https://other.example/v1/memory.get", "//other.example/v1/memory.get", "v1/memory.get"],
    ids=["a whole address", "two leading slashes", "no leading slash"],
)
async def test_a_call_to_a_route_that_is_no_path_is_refused_and_nothing_is_sent(path: str) -> None:
    """Fails when `post` or `post_with_meta` sends a call whose route is not a path on the
    server, or refuses it in another class or text than `request` and `stream` do."""
    sent: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(req)
        return httpx.Response(200, json={})

    t = Transport(_TAKEN)
    _mock(t, handler)
    for call in (t.post, t.post_with_meta):
        with pytest.raises(ValueError) as refused:
            await call(path, {})
        assert str(refused.value) == f"not a path on {_SHOWN}: {path!r}"
    await t.close()
    assert sent == []


#: Routes that are no path on the server and that a refusal does not repeat, made up.
_ROUTES_NOT_REPEATED = {
    "a user, a password and a query": (
        "https://ci:" + "pw-made-up-0001@other.example/v1/memory.get?key=made-up-0002"
    ),
    "a query alone": "v1/memory.get?key=made-up-0002",
    "a fragment": "v1/memory.get#made-up-0002",
    "longer than a line of a log holds": "v1/made-up-0002/" + "a" * 64,
    "a line break": "v1/memory.get\nmade-up-0002",
}
#: A part of each of them.
_ROUTE_PARTS = ("ci:", "made-up", "other.example", "memory.get", "key=", "@", "?", "#", "aaaa")


async def _to_request(t: Transport, path: str) -> None:
    await t.request("GET", path)


async def _to_stream(t: Transport, path: str) -> None:
    async with t.stream(path, json={}):
        pass


async def _to_post(t: Transport, path: str) -> None:
    await t.post(path, {})


async def _to_post_with_meta(t: Transport, path: str) -> None:
    await t.post_with_meta(path, {})


@pytest.mark.parametrize(
    "send",
    [_to_request, _to_stream, _to_post, _to_post_with_meta],
    ids=["request", "stream", "post", "post_with_meta"],
)
@pytest.mark.parametrize("path", _ROUTES_NOT_REPEATED.values(), ids=_ROUTES_NOT_REPEATED.keys())
async def test_a_refused_route_is_repeated_only_when_it_is_short_text_with_no_credential_mark(
    send: Any, path: str
) -> None:
    """Fails when the refusal of a route that is not a path on the server repeats a route
    that holds `@`, `?` or `#`, or that is not 1 to 64 characters of printable ASCII, in
    its message, its `repr` or its `args`, or when a request is sent."""
    sent: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(req)
        return httpx.Response(200, json={})

    t = Transport(_TAKEN)
    _mock(t, handler)
    with pytest.raises(ValueError) as refused:
        await send(t, path)
    await t.close()
    err = refused.value
    assert str(err) == f"not a path on {_SHOWN}: the path given"
    shown = "\n".join([str(err), repr(err), repr(err.args)])
    assert not any(part in shown for part in _ROUTE_PARTS)
    assert sent == []


@pytest.mark.parametrize(
    ("exc", "said"),
    [
        (httpx.ConnectError("refused"), f"cannot reach {_SHOWN}: ConnectError: refused"),
        (httpx.ReadTimeout("slow"), f"no response from {_SHOWN}: ReadTimeout: slow"),
        (httpx.ReadError("reset"), f"response from {_SHOWN} cut off: ReadError: reset"),
    ],
    ids=["never sent", "no response", "cut off"],
)
def test_an_unreachable_error_names_the_server_address_alone(
    exc: httpx.RequestError, said: str
) -> None:
    """Fails when a request that got no complete response is reported with the address's
    `user:password@`, query or fragment."""
    assert str(unreachable_error(_ADDRESS, exc)) == said


def test_an_unreachable_error_names_a_request_that_was_not_built_by_its_type_alone() -> None:
    """Fails when the error for a request the HTTP library refuses to build holds any of
    the library's text, which describes the request, headers included: the reason is
    the exception type's name, and the exception rides along as the cause."""
    refused = httpx.LocalProtocolError("Illegal header value b'Bearer key-part\\nrest-word'")
    err = unreachable_error(_ADDRESS, refused)
    assert str(err) == f"cannot reach {_SHOWN}: LocalProtocolError"
    assert not any(part in str(err) for part in ("Bearer", "key-part", "rest-word", "Illegal"))
    assert err.__cause__ is refused
    assert (err.category, err.retryable) == ("input", False)


#: A header a call or a stream gives beyond the transport's own, with a made-up value.
_GIVEN = {"X-Api-Key": "made-up-key-0001"}


async def _a_call(t: Transport) -> None:
    await t.post_with_meta("/v1/memory.set_from_messages", {}, extra_headers=_GIVEN)


async def _a_stream(t: Transport) -> None:
    async with t.stream("/v1/assistant.chat", json={}, headers=_GIVEN):
        pass


async def _a_request(t: Transport) -> None:
    await t.request("GET", "/v1/health")


#: What the error says at each place the transport raises one for a request error.
_NEVER_REACHED = "cannot reach http://x: ConnectError: refused"
_NO_RESPONSE = "no response from http://x: ReadTimeout: slow"
_NOT_BUILT = "cannot reach http://x: LocalProtocolError"


@pytest.mark.parametrize(
    ("send", "exc", "said", "category", "retryable"),
    [
        (_a_call, httpx.ConnectError("refused"), _NEVER_REACHED, "dependency", True),
        (_a_call, httpx.ReadTimeout("slow"), _NO_RESPONSE, "dependency", False),
        (_a_call, httpx.LocalProtocolError("made up"), _NOT_BUILT, "input", False),
        (_a_stream, httpx.LocalProtocolError("made up"), _NOT_BUILT, "input", False),
        (_a_request, httpx.LocalProtocolError("made up"), _NOT_BUILT, "input", False),
    ],
    ids=[
        "a call that never reached the server",
        "a call that may have run",
        "a call that was not built",
        "a stream",
        "a request outside the op registry",
    ],
)
async def test_a_request_error_keeps_the_http_library_s_error_as_its_cause_and_its_context(
    send: Any, exc: httpx.RequestError, said: str, category: str, retryable: bool
) -> None:
    """Fails when the error for a request that got no complete response, at any place a
    call, a stream or a request outside the op registry raises one, has another
    message, category or retryable flag, or when the HTTP library's error is not both
    its cause and its context."""

    def handler(req: httpx.Request) -> httpx.Response:
        raise exc

    t = Transport("http://x", api_key="made-up-token-0001", retry={"max_attempts": 1})
    _mock(t, handler)
    with pytest.raises(BackendUnavailable) as info:
        await send(t)
    await t.close()
    err = info.value
    assert (str(err), err.code, err.status) == (said, NETWORK_ERROR_CODE, 0)
    assert (err.category, err.retryable) == (category, retryable)
    assert err.request_id
    assert err.__cause__ is exc and err.__context__ is exc


def test_an_unreachable_error_keeps_the_detail_of_any_other_request_error() -> None:
    """Fails when the reason of a request error other than one the HTTP library refuses
    to build loses the library's text, which says why the server was not reached."""
    said = str(unreachable_error(_ADDRESS, httpx.ProxyError("407 Proxy Authentication Required")))
    assert said == f"cannot reach {_SHOWN}: ProxyError: 407 Proxy Authentication Required"


async def test_a_request_goes_to_the_base_address_as_given() -> None:
    """Fails when the transport sends to another address than the one it was built on."""
    sent: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(str(req.url))
        return httpx.Response(200, json={})

    t = Transport("https://loom.example/base")
    _mock(t, handler)
    await t.post("/v1/memory.get", {})
    await t.close()
    assert sent == ["https://loom.example/base/v1/memory.get"]


#: Addresses that parse as `http` or `https` with a host and hold an `@`, or its escape
#: `%40` in the host part, each with what a text shows of it.
_WITH_AT = {
    "https://ci:made-up@loom.example": "https://loom.example",
    "https://made-up@loom.example": "https://loom.example",
    "https://ci:made-up@loom.example:8443": "https://loom.example:8443",
    "http://ci:made-up@loom.example/base": "http://loom.example/base",
    "https://@loom.example": "https://loom.example",
    "https://loom.example/a@b": "<server-url>",
    "https://loom.example/base?a=@b": "<server-url>",
    "https://loom.example/base#a@b": "<server-url>",
    "https://ci%40loom.example": "<server-url>",
    "https://ci%3Amade-up%40loom.example:8443": "<server-url>",
}
_NO_USERINFO = "Transport: base_url must be an http(s) URL without user:password@"


@pytest.mark.parametrize("address", _WITH_AT)
def test_no_transport_is_built_on_an_address_that_holds_an_at(address: str) -> None:
    """Fails when a transport, an agent or the reference client is built on an `http`
    or `https` address that holds an `@`, or `%40` in its host part, when the refusal is
    another text, category or retryable flag, or when a text shows such an address
    otherwise than without its `user:password@`."""
    shown = _WITH_AT[address]
    said = _NO_USERINFO + ("; an @ in its path is written %40" if shown == "<server-url>" else "")
    for build in (
        lambda: Transport(address, api_key="sk-made-up-key"),
        lambda: Agent(org="acme", namespace="docs", agent="bot", base_url=address),
        lambda: ReferenceClient("acme", "docs", consumer="bot", base_url=address),
    ):
        with pytest.raises(LoomError) as refused:
            build()
        err = refused.value
        assert str(err) == said
        assert (err.category, err.retryable) == ("input", False)
    assert server_shown(address) == shown


def test_no_agent_is_built_on_a_profile_and_an_address_that_holds_an_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when an agent given a profile and a `base_url` that holds a
    `user:password@` is built on the server the profile signed in to, in place of the
    transport's refusal of the address it was given."""
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp_path / "credentials")
    login = {
        "server": "https://loom.example",
        "access_token": "made-up-token-0001",
        "expires_at": int(time.time()) + 3600,
    }
    (tmp_path / "credentials").write_text(json.dumps({"profiles": {"work": login}}))
    address = "https://ci:made-up@loom.example"
    with pytest.raises(LoomError) as refused:
        Agent(org="acme", namespace="docs", agent="bot", profile="work", base_url=address)
    assert str(refused.value) == _NO_USERINFO
    assert (refused.value.category, refused.value.retryable) == ("input", False)


def test_a_value_with_an_escaped_at_in_its_host_part_is_never_shown_as_given() -> None:
    """Fails when a value that is no address and holds `%40` in its host part (a
    password and no port) is shown as given, or when a transport is built on it."""
    value = "https://ci:made-up%40loom.example"
    assert server_shown(value) == "<server-url>"
    with pytest.raises(LoomError) as refused:
        Transport(value, api_key="sk-made-up-key")
    assert str(refused.value) == "Transport: base_url must be an http(s) URL with a host"


async def test_an_escaped_at_after_the_host_part_is_sent_as_given() -> None:
    """Fails when an address whose path holds `%40`, the way the refusal says to write
    an `@` of a path, is refused or sent to another address."""
    sent: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(str(req.url))
        return httpx.Response(200, json={})

    t = Transport("https://loom.example/a%40b")
    _mock(t, handler)
    await t.post("/v1/memory.get", {})
    await t.close()
    assert sent == ["https://loom.example/a%40b/v1/memory.get"]
    assert server_shown("https://loom.example/a%40b") == "https://loom.example/a%40b"


# ---- an answer with a redirect status --------------------------------------

#: The address a redirect names, made up, and the parts of it and of the bodies below.
_MOVED_TO = "https://elsewhere.example/v1/made-up-0003"
_MOVED_PARTS = ("elsewhere", "made-up-0003", "moved-word", "stored")
_REDIRECT_BODIES: dict[str, dict[str, Any]] = {
    "an empty body": {},
    "a JSON object": {"json": {"stored": True, "see": _MOVED_TO}},
    "a page": {"html": f'<a href="{_MOVED_TO}">moved-word</a>'},
}


async def _read_post(t: Transport) -> Any:
    return await t.post("/v1/memory.get", {})


async def _read_post_with_meta(t: Transport) -> Any:
    return await t.post_with_meta("/v1/memory.get", {})


async def _read_request(t: Transport) -> Any:
    return await t.request("GET", "/v1/health")


async def _read_request_json(t: Transport) -> Any:
    return await t.request_json("GET", "/v1/health")


async def _read_stream(t: Transport) -> Any:
    async with t.stream("/v1/assistant.chat", json={}) as resp:
        return resp


def _redirect_said(status: int) -> str:
    return (
        f"the server answered a redirect (HTTP {status}), which the client does not follow: "
        "set base_url to the address it redirects to"
    )


@pytest.mark.parametrize("body", _REDIRECT_BODIES.values(), ids=_REDIRECT_BODIES)
@pytest.mark.parametrize(
    "read",
    [_read_post, _read_post_with_meta, _read_request, _read_request_json, _read_stream],
    ids=["post", "post_with_meta", "request", "request_json", "stream"],
)
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_an_answer_with_a_redirect_status_is_an_error(
    status: int, read: Any, body: dict[str, Any]
) -> None:
    """Fails when an answer with a redirect status is read as the op's answer (an empty
    body as `{}`, a JSON object as data, the response handed back), when it is sent
    again, or when the error holds part of the `Location` header or of the body, which
    can name another address."""
    sent: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(req)
        headers = {"Location": _MOVED_TO, "X-Request-Id": "rid-made-up-0004"}
        return httpx.Response(status, headers=headers, **body)

    t = Transport("http://x", api_key="made-up-token-0001")
    _mock(t, handler)
    with pytest.raises(LoomError) as info:
        await read(t)
    await t.close()
    err = info.value
    assert str(err) == f"[INTERNAL_ERROR] {_redirect_said(status)}"
    assert (err.status, err.code) == (status, "INTERNAL_ERROR")
    assert (err.category, err.retryable) == ("input", False)
    assert err.detail == {"message": _redirect_said(status)}
    assert err.request_id == "rid-made-up-0004"
    assert len(sent) == 1
    shown = f"{err}{err!r}{err.detail!r}"
    assert not any(part in shown for part in _MOVED_PARTS)


#: A `Location` the HTTP library builds no request from: its port is no number.
_MOVED_TO_NO_ADDRESS = "https://elsewhere.example:made-up-0005/v1/made-up-0003"


async def _write_post(t: Transport) -> Any:
    return await t.post("/v1/memory.set", {})


async def _write_post_with_meta(t: Transport) -> Any:
    return await t.post_with_meta("/v1/memory.set", {})


@pytest.mark.parametrize(
    "read",
    [_write_post, _write_post_with_meta, _read_request, _read_request_json, _read_stream],
    ids=["post", "post_with_meta", "request", "request_json", "stream"],
)
@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
async def test_a_redirect_to_a_location_that_is_no_address_is_the_same_error(
    status: int, read: Any, sleeps: list[float]
) -> None:
    """Fails when a redirect whose `Location` the HTTP library builds no request from
    ends other than as the error of a redirect, when a write the server deduplicates
    is sent again, or when the error, its arguments, its cause or its context hold part
    of the `Location`. The stand-in answers under the transport's own client, so its
    response hook runs."""
    sent: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(req)
        return httpx.Response(status, headers={"Location": _MOVED_TO_NO_ADDRESS})

    t = Transport("http://x", api_key="made-up-token-0001")
    t._client._transport = httpx.MockTransport(handler)
    with pytest.raises(LoomError) as info:
        await read(t)
    await t.close()
    err = info.value
    assert str(err) == f"[INTERNAL_ERROR] {_redirect_said(status)}"
    assert (err.status, err.code) == (status, "INTERNAL_ERROR")
    assert (err.category, err.retryable) == ("input", False)
    assert len(sent) == 1 and sleeps == []
    shown = f"{err}{err!r}{err.args!r}{err.detail!r}{err.__cause__!r}{err.__context__!r}"
    assert not any(part in shown for part in ("elsewhere", "made-up-0005", "made-up-0003"))


@pytest.mark.parametrize("status", [300, 304, 305, 306])
async def test_a_3xx_status_that_is_no_redirect_is_read_as_an_answer(status: int) -> None:
    """Fails when a status of the 3xx range that no HTTP library answers with a second
    request raises the error of a redirect: a 304 is an answer a caller of `request`
    reads."""
    t = Transport("http://x")
    _mock(t, lambda req: httpx.Response(status))
    resp = await t.request("GET", "/v1/health")
    await t.close()
    assert resp.status_code == status


async def test_a_typed_write_answered_with_a_redirect_raises() -> None:
    """Fails when a write or a delete whose answer is a redirect returns as done: nothing
    was written at the address the client was given."""

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(301, headers={"Location": _MOVED_TO})

    agent = Agent(org="acme", namespace="docs", agent="bot", base_url="http://x")
    _mock(agent.transport, handler)
    with pytest.raises(LoomError) as written:
        await agent.memory.set("made-up-key", "a made-up value")
    with pytest.raises(LoomError) as deleted:
        await agent.memory.delete("made-up-key")
    await agent.close()
    assert (written.value.status, deleted.value.status) == (301, 301)


def test_retry_after_from_caps_and_defaults() -> None:
    def _resp(**headers: str) -> httpx.Response:
        return httpx.Response(429, headers=headers)

    assert retry_after_from(_resp()) == 1.0
    assert retry_after_from(_resp(**{"Retry-After": "7"})) == 7.0
    assert retry_after_from(_resp(**{"Retry-After": "3600"})) == 1.0  # over the 60 s cap
    assert retry_after_from(_resp(**{"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"})) == 0.0
    assert retry_after_from(_resp(), {"retry_after_s": 3}) == 3.0  # body-only hint
    assert retry_after_from(_resp(**{"Retry-After": "7"}), {"retry_after_s": 3}) == 7.0


async def test_a_429_with_an_http_date_does_not_crash_and_is_honoured(sleeps: list[float]) -> None:
    """An HTTP-date Retry-After must not raise ValueError from int()."""
    when = datetime.now(UTC) + timedelta(seconds=3)
    calls: list[int] = []

    def handler(req: httpx.Request) -> httpx.Response:
        calls.append(1)
        if len(calls) == 1:
            return httpx.Response(429, headers={"Retry-After": format_datetime(when, usegmt=True)})
        return httpx.Response(200, json={"ok": True})

    t = Transport("http://x", api_key="k")
    _mock(t, handler)
    out = await t.post("/v1/memory.set", {})
    assert out == {"ok": True} and len(calls) == 2
    assert len(sleeps) == 1 and 1.5 <= sleeps[0] <= 3.0
    await t.close()


async def test_a_429_past_the_budget_surfaces_with_the_parsed_hint_and_request_id() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "4", "X-Request-Id": "req-9"})

    t = Transport("http://x", api_key="k", pacing=False)
    _mock(t, handler)
    with pytest.raises(RateLimited) as ei:
        await t.post("/v1/memory.set", {})
    assert ei.value.retry_after_s == 4.0
    assert ei.value.request_id == "req-9" and ei.value.status == 429
    await t.close()


# ---- the credential ------------------------------------------------------


def test_repr_and_attributes_never_carry_the_key() -> None:
    key = "sk-loom-very-secret-1234"
    t = Transport("http://x", api_key=key)
    assert key not in repr(t)
    assert key not in repr(vars(t))
    assert "…1234" in repr(t)
    assert t.has_credential is True
    a = Agent(org="o", namespace="n", agent="a", api_key=key)
    assert key not in repr(a.transport)


@pytest.mark.usefixtures("token_file")  # a home with no other source: the search goes on
async def test_blank_key_sends_no_authorization_header(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LOOM_API_KEY", "   ")
    seen: list[httpx.Headers] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.headers)
        return httpx.Response(200, json={})

    a = Agent(org="o", namespace="n", agent="a", base_url="http://x")
    assert a.transport.has_credential is False
    _mock(a.transport, handler)
    await a.transport.post("/v1/ops.capabilities", {})
    assert "authorization" not in seen[0]
    assert "none" in repr(a.transport)
    await a.close()


#: Made-up keys a header cannot carry; each holds both parts `_holds_a_part_of_the_key` looks for.
_UNSENDABLE_KEYS = {
    "a line feed inside": "sk-made\nup-key",
    "a carriage return inside": "sk-made\rup-key",
    "a NUL inside": "sk-made\0up-key",
    "a tab inside": "sk-made\tup-key",
    "U+0001 inside": "sk-made\x01up-key",
    "DEL inside": "sk-made\x7fup-key",
    "U+00E9 inside": "sk-madeéup-key",
    "U+20AC inside": "sk-made€up-key",
    "a NUL at the end": "sk-madeup-key\0",
}


def _holds_a_part_of_the_key(text: str) -> bool:
    return "sk-made" in text or "up-key" in text


@pytest.mark.parametrize("key", _UNSENDABLE_KEYS.values(), ids=_UNSENDABLE_KEYS.keys())
def test_a_key_a_header_cannot_carry_is_refused_when_the_client_is_built_naming_the_option_alone(
    key: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a client is built on a key that is not printable ASCII once stripped,
    when the refusal names other than where the key came from, or when the refusal, its
    printed traceback or a log record holds a part of the key."""

    def from_the_environment() -> Agent:
        monkeypatch.setenv("LOOM_API_KEY", key)
        return Agent(org="o", namespace="n", agent="a", base_url="http://x")

    builds = [
        (lambda: Transport("http://x", api_key=key), "api_key"),
        (
            lambda: Agent(org="o", namespace="n", agent="a", base_url="http://x", api_key=key),
            "api_key",
        ),
    ]
    if "\0" not in key:  # an environment value cannot hold a NUL
        builds.append((from_the_environment, "LOOM_API_KEY"))
    with caplog.at_level("DEBUG"):
        for build, source in builds:
            with pytest.raises(LoomError) as ei:
                build()
            err = ei.value
            assert type(err) is LoomError
            assert (err.category, err.retryable) == ("input", False)
            assert str(err) == (
                f"Transport: {source} must be printable ASCII: it holds a line break or "
                "another character outside printable ASCII"
            )
            assert err.__cause__ is None and err.__context__ is None
            assert not _holds_a_part_of_the_key("".join(traceback.format_exception(err)))
    assert not any(_holds_a_part_of_the_key(r.getMessage()) for r in caplog.records)


async def _authorization_sent(t: Transport) -> str | None:
    """The `Authorization` header of a request `t` sends, as the server receives it."""
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={})

    # The transport alone is swapped, so the client keeps its default headers.
    t._client._transport = httpx.MockTransport(handler)
    await t.post("/v1/memory.get", {})
    return seen[0].headers.get("Authorization")


async def test_a_key_with_whitespace_at_its_ends_is_sent_stripped() -> None:
    """Fails when a key that only ends in a newline, or has whitespace around it, is
    refused or sent with it."""
    t = Transport("http://x", api_key=" sk-madeup-key\n")
    assert await _authorization_sent(t) == "Bearer sk-madeup-key"
    await t.close()


@pytest.mark.parametrize(
    "refused",
    [{"base_url": "not a url"}, {"base_url": "http://x", "api_key": "sk-made\nup-key"}],
    ids=["base_url", "api_key"],
)
def test_a_reference_client_raises_when_built_on_what_the_transport_refuses(
    refused: dict[str, str],
) -> None:
    """Fails when `ReferenceClient(...)`, whose calls are fail-soft, is built on a
    `base_url` or an `api_key` the transport refuses, or when the refusal holds a part
    of the key."""
    with pytest.raises(LoomError) as ei:
        ReferenceClient("acme", "bot", consumer="bot", **refused)
    assert (ei.value.category, ei.value.retryable) == ("input", False)
    assert not _holds_a_part_of_the_key("".join(traceback.format_exception(ei.value)))


@pytest.fixture
def token_file(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """`~/.loom/token` of an empty home, with no other credential source set."""
    for var in ("LOOM_API_KEY", "LOOM_BASE_URL", "LOOM_CLIENT_ID", "LOOM_PROFILE"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    (tmp_path / ".loom").mkdir()
    return tmp_path / ".loom" / "token"


def test_a_token_file_whose_first_line_a_header_cannot_carry_is_refused_naming_the_file(
    token_file: Path,
) -> None:
    """Fails when a client is built on a `~/.loom/token` whose first line is not printable
    ASCII, or when the refusal does not name the file or holds a part of its text."""
    token_file.write_text("sk-made\tup-key\n", encoding="utf-8")
    with pytest.raises(LoomError) as ei:
        Agent(org="o", namespace="n", agent="a", base_url="http://x")
    err = ei.value
    assert type(err) is LoomError
    assert (err.category, err.retryable) == ("input", False)
    assert "~/.loom/token" in str(err)
    assert err.__cause__ is None and err.__context__ is None
    assert not _holds_a_part_of_the_key("".join(traceback.format_exception(err)))


def test_a_token_file_that_starts_with_a_byte_order_mark_gives_the_key_after_the_mark(
    token_file: Path,
) -> None:
    """Fails when a `~/.loom/token` saved with a byte order mark is refused, or is sent
    with the mark."""
    token_file.write_bytes(b"\xef\xbb\xbfsk-madeup-key\n")

    async def sent() -> str | None:
        a = Agent(org="o", namespace="n", agent="a", base_url="http://x")
        try:
            return await _authorization_sent(a.transport)
        finally:
            await a.close()

    assert asyncio.run(sent()) == "Bearer sk-madeup-key"


# ---- the headers of a call and of a stream --------------------------------

#: The transport's own key in the cases below, made up.
_OWN_KEY = "made-up-token-0001"
#: A part of each made-up value and of each header name the cases below give. No text of
#: a refusal and no log record holds one.
_GIVEN_PARTS = ("made-up", "word-", "12345678901", "X-Api", "X-Auth", "X-T", "Team")
#: The loggers of the SDK and of the HTTP stack under it.
_STACK_LOGGERS = frozenset({"loom", "httpx", "httpcore", "h11", "h2", "hpack"})
_VALUE_RULE = "must be printable ASCII text with no space at either end"
_CALL_PATH = "/v1/memory.get"
_STREAM_PATH = "/v1/assistant.chat"
#: A header whose value is a key as a file holds it, line break included.
_KEY_FROM_A_FILE = {"X-Api-Key": "pw-made-up-key-0123456789\n"}
#: A request id of another form than the one the server keeps.
_ID_OF_ANOTHER_FORM = "made-up id 0003"
#: The characters of an HTTP token, written here apart from the SDK's own alphabet.
_TOKEN_ALPHABET = "!#$%&'*+-.^_`|~" + string.digits + string.ascii_letters

#: Header values a request cannot carry.
_REFUSED_VALUES: dict[str, Any] = {
    "a number": 12345678901,
    "None": None,
    "a list": ["pw-made-up-key-0123456789"],
    "a line break inside": "made-up-first\nmade-up-second",
    "a line break at the end": "pw-made-up-key-0123456789\n",
    "a carriage return": "made-up-first\rmade-up-second",
    "a NUL": "made-up-first\0made-up-second",
    "a tab inside": "made-up-first\tmade-up-second",
    "a space at the start": " pw-made-up-key-0123456789",
    "a space at the end": "pw-made-up-key-0123456789 ",
    "a Latin-1 character": "made-up-firstémade-up-second",
    "a character beyond Latin-1": "made-up-first€made-up-second",
    "bytes with a line break": b"made-up-first\nmade-up-second",
    "bytes outside ASCII": b"made-up-first\xe9made-up-second",
}

#: Header names a request cannot carry.
_REFUSED_NAMES: dict[str, Any] = {
    "a number": 5,
    "None": None,
    "a space inside": "X Team",
    "a colon at the end": "X-Team:",
    "a colon at the start": ":X-Team",
    "a line break at the end": "X-Team\n",
    "a character outside ASCII": "X-Téam",
    "the empty name": "",
    "bytes with a space": b"X Team",
}

#: The header names the HTTP library keeps for itself, as a refusal lists them.
_KEPT_NAMES = (
    "Connection",
    "Content-Length",
    "Expect",
    "Host",
    "Keep-Alive",
    "Proxy-Connection",
    "TE",
    "Transfer-Encoding",
    "Upgrade",
)
_KEPT_RULE = (
    "is one the HTTP library keeps for itself: Connection, Content-Length, Expect, Host, "
    "Keep-Alive, Proxy-Connection, TE, Transfer-Encoding or Upgrade"
)
#: Each kept name as a caller can write it: as listed, in lower case, in upper case and
#: as `bytes`, and one name in mixed case.
_KEPT_AS_GIVEN: dict[str, Any] = {
    **{name: name for name in _KEPT_NAMES},
    **{name.lower(): name.lower() for name in _KEPT_NAMES},
    **{name.upper(): name.upper() for name in _KEPT_NAMES},
    "hOsT": "hOsT",
    **{f"{name} as bytes": name.encode("ascii") for name in _KEPT_NAMES},
}

#: Headers `extra_headers` is refused for, and the rule each is refused by.
_REFUSED_EXTRA_HEADERS: dict[str, tuple[Any, str]] = {
    "a value no request carries": (
        _KEY_FROM_A_FILE,
        f"a header value of extra_headers {_VALUE_RULE}",
    ),
    "a kept name": ({"Host": "made-up-team"}, f"a header name of extra_headers {_KEPT_RULE}"),
}

#: Idempotency keys a header cannot carry.
_REFUSED_KEYS: dict[str, Any] = {
    "a line break inside": "word-a\nword-b",
    "a character outside ASCII": "word-a€word-b",
    "a number": 12345678901,
    "a space at its start": " word-a",
}

#: Headers a request carries, each a name and a value.
_CARRIED: dict[str, tuple[Any, Any]] = {
    "a bytes name": (b"X-Team", "made-up-team"),
    "a bytes value": ("X-Team", b"made-up-team"),
    "an empty value": ("X-Team", ""),
    "a space inside a value": ("X-Team", "made-up team"),
    "a value of U+0021 alone": ("X-Team", "!"),
    "a value of U+007E alone": ("X-Team", "~"),
    "a name of every token character": (_TOKEN_ALPHABET, "made-up-team"),
}


async def _in_extra_headers(t: Transport, given: Any) -> None:
    await t.post_with_meta(_CALL_PATH, {}, extra_headers=given)


async def _in_extra_headers_beside_a_request_id(t: Transport, given: Any) -> None:
    await t.post_with_meta(_CALL_PATH, {}, request_id=_ID_OF_ANOTHER_FORM, extra_headers=given)


async def _in_stream_headers(t: Transport, given: Any) -> None:
    async with t.stream(_STREAM_PATH, json={}, headers=given):
        pass


async def _from_the_hook(t: Transport, given: Any) -> None:
    async def hook(op_path: str, payload: dict[str, Any]) -> Any:
        return given

    t.before_post = hook
    await t.post_with_meta(_CALL_PATH, {})


#: Each way a caller's headers reach a request: what sends them, the path they are sent
#: to and what a refusal calls their source.
_ENTRIES: dict[str, tuple[Any, str, str]] = {
    "extra_headers of a call": (_in_extra_headers, _CALL_PATH, "extra_headers"),
    "headers of a stream": (_in_stream_headers, _STREAM_PATH, "headers"),
    "what a before_post hook returns": (_from_the_hook, _CALL_PATH, "the before_post hook"),
}


def _recording(sent: list[httpx.Request]) -> Transport:
    """A transport built on a made-up key whose requests land in `sent`."""

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(req)
        return httpx.Response(200, json={})

    t = Transport("http://x", api_key=_OWN_KEY, retry={"max_attempts": 1})
    # The transport alone is swapped, so the client keeps its default headers.
    t._client._transport = httpx.MockTransport(handler)
    return t


def _texts_of(err: BaseException) -> str:
    """Where a value could stand in `err`: its message, its `repr`, its `args` and the
    source line of each frame of its traceback. A frame's file name is left out: the
    folder of a checkout is no part of an error."""
    lines = [frame.line or "" for frame in traceback.extract_tb(err.__traceback__)]
    return "\n".join([str(err), repr(err), repr(err.args), *lines])


def _is_the_refusal(err: BaseException, caplog: pytest.LogCaptureFixture) -> None:
    """`err` is the SDK's own refusal of a header: a plain `LoomError` classed `input`,
    with no cause and no context, that no log record goes with, and no text of it holds a
    part of a value or of a header name that was given."""
    assert type(err) is LoomError
    assert (err.category, err.retryable, err.status, err.request_id) == ("input", False, 0, "")
    assert err.code == LoomError.code
    assert err.__cause__ is None and err.__context__ is None
    shown = _texts_of(err)
    assert not any(part in shown for part in _GIVEN_PARTS)
    assert [r.name for r in caplog.records if r.name.partition(".")[0] in _STACK_LOGGERS] == []
    for record in caplog.records:
        logged = record.getMessage() + repr(record.args)
        assert not any(part in logged for part in _GIVEN_PARTS)


async def _refusal(
    entry: tuple[Any, str, str], given: Any, caplog: pytest.LogCaptureFixture
) -> str:
    """The text of the error a call or a stream raises for the headers `given`, once it is
    shown to be the refusal and that no request was sent. Records are captured on the
    root logger at DEBUG, so a line of the HTTP stack counts."""
    send = entry[0]
    sent: list[httpx.Request] = []
    t = _recording(sent)
    with caplog.at_level(logging.DEBUG), pytest.raises(LoomError) as refused:
        await send(t, given)
    await t.close()
    _is_the_refusal(refused.value, caplog)
    assert sent == []
    return str(refused.value)


@pytest.mark.parametrize("entry", _ENTRIES.values(), ids=_ENTRIES.keys())
@pytest.mark.parametrize("value", _REFUSED_VALUES.values(), ids=_REFUSED_VALUES.keys())
async def test_a_header_value_a_request_cannot_carry_raises_one_error_and_nothing_is_sent(
    entry: tuple[Any, str, str], value: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a header value that is not printable ASCII text with no space at either
    end, in `str` or in `bytes`, is sent, raises another error than the SDK's refusal, or
    when a text of the refusal or a log record holds a part of a header."""
    given = {"X-Auth-Token": "made-up-token-0002", "X-Api-Key": value}
    said = await _refusal(entry, given, caplog)
    assert said == f"{entry[1]}: not sent: a header value of {entry[2]} {_VALUE_RULE}"


@pytest.mark.parametrize("entry", _ENTRIES.values(), ids=_ENTRIES.keys())
@pytest.mark.parametrize("name", _REFUSED_NAMES.values(), ids=_REFUSED_NAMES.keys())
async def test_a_header_name_a_request_cannot_carry_raises_one_error_and_nothing_is_sent(
    entry: tuple[Any, str, str], name: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a header whose name is not an HTTP token, in `str` or in `bytes`, is
    sent, raises another error than the SDK's refusal, or when a text of the refusal or a
    log record holds a part of a header."""
    given = {"X-Auth-Token": "made-up-token-0002", name: "made-up-team"}
    said = await _refusal(entry, given, caplog)
    assert said == f"{entry[1]}: not sent: a header name of {entry[2]} is not an HTTP token"


@pytest.mark.parametrize("entry", _ENTRIES.values(), ids=_ENTRIES.keys())
@pytest.mark.parametrize("name", _KEPT_AS_GIVEN.values(), ids=_KEPT_AS_GIVEN.keys())
async def test_a_header_name_the_http_library_keeps_for_itself_raises_one_error_and_nothing_is_sent(
    entry: tuple[Any, str, str], name: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a header whose name the HTTP library reads or writes itself, in any
    letter case, in `str` or in `bytes`, is sent beside a header a request carries, raises
    another error than the SDK's refusal, or when a text of the refusal or a log record
    holds a part of a header's value."""
    given = {"X-Auth-Token": "made-up-token-0002", name: "made-up-team"}
    said = await _refusal(entry, given, caplog)
    assert said == f"{entry[1]}: not sent: a header name of {entry[2]} {_KEPT_RULE}"


@pytest.mark.parametrize("entry", _ENTRIES.values(), ids=_ENTRIES.keys())
@pytest.mark.parametrize(
    ("given", "rule"),
    [
        ({"Host": "made-up-first\nmade-up-second"}, _KEPT_RULE),
        ({"Host:": "made-up-team"}, "is not an HTTP token"),
    ],
    ids=["a kept name with a value no request carries", "a kept name followed by a colon"],
)
async def test_a_header_is_refused_for_a_name_that_is_no_token_then_a_kept_name_then_its_value(
    entry: tuple[Any, str, str], given: Any, rule: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a header whose name the HTTP library keeps for itself is refused for its
    value, or when a name that is no HTTP token is refused as a kept name."""
    said = await _refusal(entry, given, caplog)
    assert said == f"{entry[1]}: not sent: a header name of {entry[2]} {rule}"


@pytest.mark.parametrize("key", _REFUSED_KEYS.values(), ids=_REFUSED_KEYS.keys())
async def test_an_idempotency_key_a_header_cannot_carry_is_refused_naming_the_argument(
    key: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a call whose `idempotency_key` a header cannot carry is sent, or when
    its refusal names anything but the argument or holds a part of the key."""
    sent: list[httpx.Request] = []
    t = _recording(sent)
    with caplog.at_level(logging.DEBUG), pytest.raises(LoomError) as refused:
        await t.post("/v1/memory.set", {}, key)
    await t.close()
    _is_the_refusal(refused.value, caplog)
    assert str(refused.value) == f"/v1/memory.set: not sent: idempotency_key {_VALUE_RULE}"
    assert sent == []


def _carried_as_a_value(value: Any) -> bool:
    """Whether the value rule admits `value`."""
    try:
        check_header_value(_CALL_PATH, value, "value")
    except LoomError:
        return False
    return True


@pytest.mark.parametrize("as_given", [str, lambda text: text.encode("ascii")], ids=["str", "bytes"])
def test_a_name_admits_the_token_alphabet_alone_and_a_value_printable_ascii_alone(
    as_given: Any,
) -> None:
    """Fails when a header name admits an ASCII character that is no HTTP token character
    or refuses one that is, or when a header value admits an ASCII character outside
    U+0020 to U+007E, a space at an end, or refuses a printable one, alone or inside a
    longer name or value, in `str` or in `bytes`."""
    every = [chr(point) for point in range(128)]
    token = set(_TOKEN_ALPHABET)
    printable = {chr(point) for point in range(0x20, 0x7F)}

    def admitted(rule: Any, before: str, after: str) -> set[str]:
        return {c for c in every if rule(as_given(before + c + after))}

    assert admitted(is_header_name, "", "") == token
    assert admitted(is_header_name, "X", "Y") == token
    assert admitted(is_header_name, "", "Y") == token
    assert admitted(is_header_name, "X", "") == token
    assert admitted(_carried_as_a_value, "", "") == printable - {" "}
    assert admitted(_carried_as_a_value, "a", "b") == printable
    assert admitted(_carried_as_a_value, "", "b") == printable - {" "}
    assert admitted(_carried_as_a_value, "a", "") == printable - {" "}


_REFUSED_EXTRA = pytest.mark.parametrize(
    ("given", "rule"), _REFUSED_EXTRA_HEADERS.values(), ids=_REFUSED_EXTRA_HEADERS.keys()
)


@_REFUSED_EXTRA
async def test_a_call_whose_extra_headers_are_refused_writes_no_record_for_its_request_id(
    given: Any, rule: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when the headers a caller gives, a value no request carries or a name the
    HTTP library keeps for itself, are checked after the call's `request_id` is read, so
    that a call that is refused writes a log record."""
    entry = (_in_extra_headers_beside_a_request_id, _CALL_PATH, "extra_headers")
    said = await _refusal(entry, given, caplog)
    assert said == f"{_CALL_PATH}: not sent: {rule}"


@_REFUSED_EXTRA
async def test_a_call_whose_extra_headers_are_refused_does_not_run_the_before_post_hook(
    given: Any, rule: str
) -> None:
    """Fails when the headers a caller gives, a value no request carries or a name the
    HTTP library keeps for itself, are checked after the `before_post` hook ran."""
    ran: list[str] = []

    async def hook(op_path: str, payload: dict[str, Any]) -> dict[str, str]:
        ran.append(op_path)
        return {}

    sent: list[httpx.Request] = []
    t = _recording(sent)
    t.before_post = hook
    with pytest.raises(LoomError) as refused:
        await _in_extra_headers(t, given)
    await t.close()
    assert str(refused.value) == f"{_CALL_PATH}: not sent: {rule}"
    assert (ran, sent) == ([], [])


class _CountingBackend(httpcore.AsyncMockBackend):
    """A network backend that answers with canned bytes and counts the connections
    opened on it."""

    connects = 0

    async def connect_tcp(self, *args: Any, **kwargs: Any) -> Any:
        self.connects += 1
        return await super().connect_tcp(*args, **kwargs)


def _answer(http2: bool) -> list[bytes]:
    """The bytes of a 200 with the body `{}`, as each HTTP version frames it."""
    if not http2:
        return [b"HTTP/1.1 200 OK\r\n", b"Content-Length: 2\r\n", b"\r\n", b"{}"]
    frame = hyperframe.frame
    status = hpack.Encoder().encode([(b":status", b"200")])
    return [
        frame.SettingsFrame().serialize(),
        frame.HeadersFrame(stream_id=1, data=status, flags=["END_HEADERS"]).serialize(),
        frame.DataFrame(stream_id=1, data=b"{}", flags=["END_STREAM"]).serialize(),
    ]


def _on_the_library_path(http2: bool) -> tuple[Transport, _CountingBackend]:
    """A transport whose requests take the HTTP library's own path for one HTTP version,
    over canned answer bytes and no socket, and the backend that counts its connections.
    The canned bytes answer one request."""
    t = Transport("https://x" if http2 else "http://x", api_key=_OWN_KEY, retry={"max_attempts": 1})
    backend = _CountingBackend(_answer(http2), http2=http2)
    real = httpx.AsyncHTTPTransport(http2=http2)
    real._pool = httpcore.AsyncConnectionPool(http2=http2, network_backend=backend)
    t._client._transport = real
    return t, backend


@pytest.mark.parametrize("http2", [False, True], ids=["HTTP/1.1", "HTTP/2"])
async def test_a_header_a_request_cannot_carry_opens_no_connection_on_either_http_version(
    http2: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a call whose header a request cannot carry is refused in another way
    on one HTTP version than on the other, opens a connection, or when a text or a
    record holds the value. A call whose header a request carries is answered over one
    connection first, so the count that does not move is the library's own."""
    t, backend = _on_the_library_path(http2)
    carried = await t.post_with_meta(_CALL_PATH, {}, extra_headers={"X-Team": "made-up team"})
    assert (carried.status, backend.connects) == (200, 1)
    caplog.clear()
    with caplog.at_level(logging.DEBUG), pytest.raises(LoomError) as refused:
        await _in_extra_headers(t, _KEY_FROM_A_FILE)
    await t.close()
    _is_the_refusal(refused.value, caplog)
    assert str(refused.value) == (
        f"{_CALL_PATH}: not sent: a header value of extra_headers {_VALUE_RULE}"
    )
    assert backend.connects == 1


@pytest.mark.parametrize("http2", [False, True], ids=["HTTP/1.1", "HTTP/2"])
@pytest.mark.parametrize("name", ["TE", "Host"])
async def test_a_header_name_the_http_library_keeps_for_itself_opens_no_connection_on_either_version(
    name: str, http2: bool, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a call with a header named `TE` or `Host` is sent on one HTTP version or
    the other, is refused by another error than the SDK's own, opens a connection, or when
    a text or a record holds the header's value."""
    t, backend = _on_the_library_path(http2)
    given = {name: "made-up-team"}
    with caplog.at_level(logging.DEBUG), pytest.raises(LoomError) as refused:
        await _in_extra_headers(t, given)
    await t.close()
    _is_the_refusal(refused.value, caplog)
    assert str(refused.value) == (
        f"{_CALL_PATH}: not sent: a header name of extra_headers {_KEPT_RULE}"
    )
    assert backend.connects == 0


@pytest.mark.parametrize("http2", [False, True], ids=["HTTP/1.1", "HTTP/2"])
@pytest.mark.parametrize(("name", "value"), _CARRIED.values(), ids=_CARRIED.keys())
async def test_a_header_a_request_can_carry_is_answered_on_either_http_version(
    name: Any, value: Any, http2: bool
) -> None:
    """Fails when the HTTP library refuses, on one HTTP version or the other, a header
    whose name is an HTTP token and whose value is printable ASCII text with no space at
    either end, or when its call opens another number of connections than one."""
    t, backend = _on_the_library_path(http2)
    answered = await t.post_with_meta(_CALL_PATH, {}, extra_headers={name: value})
    await t.close()
    assert (answered.status, backend.connects) == (200, 1)


@pytest.mark.parametrize(("name", "value"), _CARRIED.values(), ids=_CARRIED.keys())
async def test_a_header_a_request_can_carry_is_sent_as_given_by_a_call_and_by_a_stream(
    name: Any, value: Any
) -> None:
    """Fails when a header whose name is an HTTP token and whose value is printable ASCII
    text with no space at either end, in `str` or in `bytes`, is refused, or reaches the
    server under another name or with another value."""

    def as_bytes(text: Any) -> bytes:
        return text if isinstance(text, bytes) else text.encode("ascii")

    sent: list[httpx.Request] = []
    t = _recording(sent)
    for send in (_in_extra_headers, _in_stream_headers):
        await send(t, {name: value})
    await t.close()
    assert [(as_bytes(name), as_bytes(value)) in req.headers.raw for req in sent] == [True, True]


# ---- identifying headers and the response envelope ----------------------


async def test_every_request_identifies_the_sdk_and_carries_a_request_id() -> None:
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"ok": True})

    t = Transport("http://x", api_key="k")
    _mock(t, handler)
    await t.post("/v1/memory.get", {})
    h = seen[0].headers
    assert h["User-Agent"] == SDK_IDENT == f"loom-py/{loom.__version__}"
    assert h["X-Loom-SDK"] == SDK_IDENT
    v = sys.version_info
    assert h["X-Loom-Runtime"].startswith(f"python/{v.major}.{v.minor}.{v.micro} ")
    assert h["X-Loom-Retry-Count"] == "0"
    assert re.fullmatch(r"[0-9a-f-]{36}", h["X-Request-Id"])
    await t.close()


async def test_retry_count_header_increments_across_a_5xx_retry() -> None:
    counts: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        counts.append(req.headers["X-Loom-Retry-Count"])
        if len(counts) < 3:
            return httpx.Response(502, text="bad gateway")
        return httpx.Response(200, json={"ok": True})

    t = Transport("http://x", api_key="k")
    _mock(t, handler)
    assert await t.post("/v1/memory.get", {}) == {"ok": True}
    assert counts == ["0", "1", "2"]
    await t.close()


async def test_attempts_keep_counting_across_a_429_pacing_wait(sleeps: list[float]) -> None:
    script = [503, 429, 503, 200]
    counts: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        counts.append(req.headers["X-Loom-Retry-Count"])
        status = script[len(counts) - 1]
        return httpx.Response(
            status, json={"detail": {"code": "OVERLOADED"}} if status != 200 else {}
        )

    t = Transport("http://x")
    _mock(t, handler)
    r = await t.post_with_meta("/v1/memory.get", {})
    await t.close()
    assert counts == ["0", "1", "2", "3"] and r.attempts == 4


async def test_agent_close_closes_the_pool_even_when_the_flush_fails() -> None:
    a = Agent(org="o", namespace="n", agent="a", base_url="http://x", api_key="k")

    async def boom() -> None:
        raise RuntimeError("flush failed")

    a.memory.flush_sets = boom  # type: ignore[method-assign]
    with pytest.raises(RuntimeError):
        await a.close()
    assert a.transport._client.is_closed


async def test_post_with_meta_returns_the_server_metadata() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"hits": []},
            headers={
                "X-Request-Id": req.headers["X-Request-Id"],
                "X-Schema-Version": "2026-09-16",
                "Server-Timing": 'app;dur=12.5, ch;dur=3.1;desc="2 statements, 4 kB"',
                "X-RateLimit-Limit": "100",
                "X-RateLimit-Remaining": "99",
                "X-RateLimit-Reset": "5",
            },
        )

    t = Transport("http://x", api_key="k")
    _mock(t, handler)
    r = await t.post_with_meta("/v1/memory.search", {}, request_id="my-req")
    assert isinstance(r, CallResult)
    assert r.data == {"hits": []} and r.status == 200 and r.attempts == 1
    assert r.request_id == "my-req" and r.schema_version == "2026-09-16"
    assert r.server_timing_ms == 12.5
    assert r.rate_limit is not None and (r.rate_limit.limit, r.rate_limit.remaining) == (100, 99)
    assert t.rate_limit("/v1/memory.search") is r.rate_limit
    await t.close()


@pytest.mark.parametrize(
    "given",
    ["my id", "A" * 4000 + "!", "made-up\nid-0004"],
    ids=["a space inside", "4,000 characters", "a line break inside"],
)
async def test_a_request_id_the_server_would_replace_is_not_sent(
    given: str, caplog: pytest.LogCaptureFixture
) -> None:
    """Fails when a `request_id` of another form than the server keeps is sent, is
    replaced with another number of WARNING records than one, or when that record holds a
    part of the id."""
    sent: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(req.headers["X-Request-Id"])
        return httpx.Response(200, json={}, headers={"X-Request-Id": req.headers["X-Request-Id"]})

    t = Transport("http://x", api_key="k")
    _mock(t, handler)
    kept = await t.post_with_meta("/v1/memory.search", {}, request_id="dbg-0001")
    with caplog.at_level("WARNING", logger="loom"):
        replaced = await t.post_with_meta("/v1/memory.search", {}, request_id=given)
    warned = [r for r in caplog.records if r.levelname == "WARNING"]
    assert [r.getMessage() for r in warned] == [
        "/v1/memory.search request_id is not 1-64 letters, digits, '.', '_' or '-'; "
        "sending a generated id"
    ]
    assert [r.name for r in caplog.records if given[:4] in r.getMessage() + repr(r.args)] == []
    assert sent[0] == "dbg-0001" and kept.request_id == "dbg-0001"
    assert str(uuid.UUID(sent[1])) == sent[1] and replaced.request_id == sent[1]
    await t.close()


async def test_post_with_meta_sends_the_extra_headers() -> None:
    seen: list[httpx.Headers] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req.headers)
        return httpx.Response(200, json={"results": []})

    t = Transport("http://x", api_key="k")
    _mock(t, handler)
    await t.post_with_meta("/v1/memory.search", {}, extra_headers={"X-Loom-Run-Id": "r1"})
    assert seen[0]["X-Loom-Run-Id"] == "r1" and seen[0]["X-Request-Id"]
    await t.close()


async def test_agent_call_with_meta_stamps_identity_and_returns_metadata() -> None:
    bodies: list[dict[str, Any]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        import json

        bodies.append(json.loads(req.content))
        return httpx.Response(200, json={"n": 1}, headers={"X-Request-Id": "abc"})

    a = Agent(org="o", namespace="n", agent="bot", api_key="k", base_url="http://x")
    _mock(a.transport, handler)
    r = await a.call_with_meta("memory.count", user_id="u1")
    assert r.data == {"n": 1} and r.request_id == "abc"
    assert (
        bodies[0]["org"] == "o" and bodies[0]["user_id"] == "u1" and bodies[0]["session_id"] == "-"
    )
    assert await a.call("memory.count") == {"n": 1}
    await a.close()


async def test_errors_carry_request_id_status_and_the_5xx_body_class() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("missing"):
            return httpx.Response(
                404, json={"detail": "Not Found"}, headers={"X-Request-Id": "r404"}
            )
        # A server before the Retry-After header: the hint is in the body only.
        return httpx.Response(
            503,
            json={"detail": {"code": "OVERLOADED", "message": "pool busy", "retry_after_s": 2}},
            headers={"X-Request-Id": "r503"},
        )

    t = Transport("http://x", api_key="k")
    _mock(t, handler)
    with pytest.raises(NotFound) as e404:
        await t.post("/v1/nope.missing", {})
    assert e404.value.request_id == "r404" and e404.value.status == 404
    with pytest.raises(Overloaded) as e503:
        await t.post("/v1/memory.get", {})
    assert e503.value.request_id == "r503" and e503.value.retry_after_s == 2.0
    assert e503.value.status == 503
    await t.close()


@pytest.mark.parametrize(
    ("exc", "said"),
    [
        (httpx.ReadError("connection reset"), "response from http://x cut off: ReadError"),
        (httpx.RemoteProtocolError("peer closed"), "response from http://x cut off"),
        (httpx.WriteError("broken pipe"), "no response from http://x: WriteError"),
        (httpx.WriteTimeout("slow"), "no response from http://x: WriteTimeout"),
        (httpx.ProxyError("407"), "cannot reach http://x: ProxyError"),
    ],
)
async def test_every_other_httpx_failure_is_typed_and_not_retried_on_an_op_that_is_not_idempotent(
    exc: Exception, said: str
) -> None:
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        raise exc

    t = Transport("http://x")
    _mock(t, handler)
    with pytest.raises(BackendUnavailable, match=re.escape(said)) as info:
        await t.post("/v1/memory.set_from_messages", {})
    await t.close()
    assert info.value.code == NETWORK_ERROR_CODE and info.value.__cause__ is exc
    assert info.value.request_id and calls == 1
    assert (info.value.category, info.value.retryable) == ("dependency", False)


@pytest.mark.parametrize(
    "resp",
    [
        httpx.Response(200, text="<html>proxy login</html>" + "x" * 500),
        httpx.Response(200, json=[1, 2]),
        httpx.Response(200, json="ok"),
    ],
    ids=["html", "list", "string"],
)
async def test_a_2xx_body_that_is_not_a_json_object_is_invalid_response(
    resp: httpx.Response,
) -> None:
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return resp

    t = Transport("http://x")
    _mock(t, handler)
    with pytest.raises(LoomError) as info:
        await t.post("/v1/memory.get", {})
    await t.close()
    err = info.value
    assert type(err) is LoomError and err.code == INVALID_RESPONSE_CODE
    assert err.status == 200 and err.request_id and calls == 1
    assert len(str(err)) < 300
    assert err.detail["message"] == resp.text[:200]


async def test_an_empty_2xx_body_is_an_empty_object() -> None:
    t = Transport("http://x")
    _mock(t, lambda req: httpx.Response(204))
    assert await t.post("/v1/memory.delete", {}) == {}
    await t.close()


# ---- packaging -----------------------------------------------------------


def test_version_is_single_sourced_and_the_package_is_typed() -> None:
    pyproject = (SDK_ROOT / "pyproject.toml").read_text()
    m = re.search(r'^version = "([^"]+)"', pyproject, re.M)
    assert m and m.group(1) == loom.__version__
    assert (SDK_ROOT / "loom" / "py.typed").exists()
    assert '"Typing :: Typed"' in pyproject
    assert "__version__" in loom.__all__


def test_each_sdk_package_ships_the_repository_license() -> None:
    # The packages cannot reach the root LICENSE, so they carry byte-identical copies.
    root = SDK_ROOT.parents[1] / "LICENSE"
    for sdk in ("python", "typescript"):
        assert (SDK_ROOT.parent / sdk / "LICENSE").read_bytes() == root.read_bytes()


def test_app_duration_reads_the_app_metric_of_server_timing() -> None:
    from loom.transport import app_duration_ms

    assert app_duration_ms('ch;dur=3.1;desc="2 statements", app;dur=42') == 42.0
    assert app_duration_ms("app;dur=9") == 9.0
    assert app_duration_ms("ch;dur=3") is None
    assert app_duration_ms("app;dur=x") is None
    assert app_duration_ms(None) is None


def test_search_hit_keeps_only_numeric_score_components() -> None:
    from loom.memory import _parse_search_hit

    hit = _parse_search_hit(
        {
            "memory_key": "k",
            "memory_type": "semantic",
            "content_excerpt": "x",
            "distance": 0.1,
            "similarity": 0.9,
            "score_components": {"sim": 0.5, "boost": 2, "why": "text"},
        }
    )
    assert hit.score_components == {"sim": 0.5, "boost": 2.0}
