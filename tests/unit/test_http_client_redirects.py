"""A shared client of `server.clients._http` sends a request, with its headers and its
body, only to the scheme, host and port it was built for: a redirect within them is
followed, and a redirect to any other address is the answer."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import certifi
import httpx
import pytest

from server.auth import machines
from server.clients import _http, _retry
from server.clients.coverage_source import HttpCoverageSource

_REDIRECTS = (301, 302, 303, 307, 308)
# The address a request goes to, and the `Location` its answer names, for each way a
# redirect leaves the scheme, host and port of the request.
_ELSEWHERE = {
    "another host": ("https://api.provider.test/v1/messages", "https://elsewhere.test/v1/messages"),
    "another port": (
        "https://api.provider.test/v1/messages",
        "https://api.provider.test:8443/v1/messages",
    ),
    "https to http": (
        "https://api.provider.test/v1/messages",
        "http://api.provider.test/v1/messages",
    ),
    "http to https": (
        "http://api.provider.test/v1/messages",
        "https://api.provider.test/v1/messages",
    ),
    "another host, with no scheme": (
        "https://api.provider.test/v1/messages",
        "//elsewhere.test/v1/messages",
    ),
    "another host, with the request's host as its user info": (
        "https://api.provider.test/v1/messages",
        "https://api.provider.test@elsewhere.test/v1/messages",
    ),
    "the request's host with a trailing dot": (
        "https://api.provider.test/v1/messages",
        "https://api.provider.test./v1/messages",
    ),
}
_HEADERS = {"Authorization": "Bearer made-up", "x-api-key": "k1", "X-Made-Up": "v"}
_BODY = b'{"input": "text"}'


def _answers(
    seen: list[httpx.Request], status: int, location: str, then: httpx.Response | None = None
) -> httpx.AsyncClient:
    """A client of the factory whose transport keeps each request it is sent, answers the
    first with `status` and `location`, and any later one with `then` (a 200 with an
    empty object when not given)."""

    def answer(request: httpx.Request) -> httpx.Response:
        request.read()
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(status, headers={"Location": location}, json={"moved": True})
        return httpx.Response(200, json={}) if then is None else then

    return _http._build(transport=httpx.MockTransport(answer))


@pytest.mark.parametrize("to", _ELSEWHERE)
@pytest.mark.parametrize("status", _REDIRECTS)
@pytest.mark.asyncio
async def test_a_redirect_to_another_origin_is_the_answer_and_nothing_is_sent_there(
    status: int, to: str
) -> None:
    """Fails when a redirect to another host, another port or another scheme gets a
    second request, with or without the credential headers and the body, or when the
    answer is anything but the redirect with no request held for the address it names."""
    url, location = _ELSEWHERE[to]
    seen: list[httpx.Request] = []
    async with _answers(seen, status, location) as client:
        answer = await client.post(url, headers=_HEADERS, content=_BODY)
    assert [str(r.url) for r in seen] == [url]
    assert answer.status_code == status and answer.json() == {"moved": True}
    assert answer.next_request is None


@pytest.mark.parametrize("status", _REDIRECTS)
@pytest.mark.asyncio
async def test_a_stream_and_a_basic_credential_are_held_to_the_same_rule(status: int) -> None:
    """Fails when a streamed call, or a call that signs with a basic credential, sends a
    second request to the address a redirect to another host names."""
    url, location = _ELSEWHERE["another host"]
    streamed: list[httpx.Request] = []
    async with _answers(streamed, status, location) as client:
        async with client.stream("POST", url, headers=_HEADERS, content=_BODY) as answer:
            await answer.aread()
    assert [str(r.url) for r in streamed] == [url]
    assert answer.status_code == status and answer.next_request is None
    signed: list[httpx.Request] = []
    async with _answers(signed, status, location) as client:
        answer = await client.post(url, content=_BODY, auth=httpx.BasicAuth("reader", "made-up"))
    assert [str(r.url) for r in signed] == [url]
    assert signed[0].headers["Authorization"].startswith("Basic ")
    assert answer.status_code == status and answer.next_request is None


@pytest.mark.parametrize(
    "location",
    [
        "/v1/messages/",
        "https://api.provider.test/v1/messages/",
        "https://api.provider.test:443/x",
        "https://API.PROVIDER.TEST/v1/messages/",
    ],
)
@pytest.mark.parametrize("status", [307, 308])
@pytest.mark.asyncio
async def test_a_307_or_a_308_within_the_origin_sends_the_request_again_as_it_was(
    status: int, location: str
) -> None:
    """Fails when a 307 or a 308 to the same scheme, host and port, as a path, as an
    address, with the default port written out or with the host in upper case, is not
    followed, or is followed without the request's method, headers or body."""
    seen: list[httpx.Request] = []
    async with _answers(seen, status, location) as client:
        answer = await client.post(
            "https://api.provider.test/v1/messages", headers=_HEADERS, content=_BODY
        )
    assert answer.status_code == 200
    assert [r.method for r in seen] == ["POST", "POST"]
    assert seen[1].url.host == "api.provider.test" and seen[1].url.port is None
    assert {name: seen[1].headers[name] for name in _HEADERS} == _HEADERS
    assert seen[1].content == _BODY


@pytest.mark.parametrize("status", [301, 302, 303])
@pytest.mark.asyncio
async def test_a_post_answered_a_301_a_302_or_a_303_within_the_origin_is_read_with_a_get(
    status: int,
) -> None:
    """Fails when a 301, a 302 or a 303 that answers a POST within the origin is not
    followed, is followed with the method or the body of the request it answers, or is
    followed without the request's headers."""
    seen: list[httpx.Request] = []
    async with _answers(seen, status, "/v1/elsewhere") as client:
        answer = await client.post(
            "https://api.provider.test/v1/messages", headers=_HEADERS, content=_BODY
        )
    assert answer.status_code == 200
    assert [(r.method, r.url.path, r.content) for r in seen] == [
        ("POST", "/v1/messages", _BODY),
        ("GET", "/v1/elsewhere", b""),
    ]
    assert {name: seen[1].headers[name] for name in _HEADERS} == _HEADERS


@pytest.mark.asyncio
async def test_a_call_that_asks_for_no_redirect_sends_one_request() -> None:
    """Fails when a call that passes `follow_redirects=False` sends a second request
    for a redirect within the origin, or holds a request for the address it names."""
    seen: list[httpx.Request] = []
    async with _answers(seen, 307, "/v1/messages/") as client:
        answer = await client.post(
            "https://api.provider.test/v1/messages", content=_BODY, follow_redirects=False
        )
    assert len(seen) == 1
    assert answer.status_code == 307 and answer.next_request is None


@pytest.mark.asyncio
async def test_a_redirect_loop_within_the_origin_ends() -> None:
    """Fails when an address that answers every request a redirect to itself is
    requested without end, or more often than the library's own bound allows."""
    seen: list[httpx.Request] = []

    def loop(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(307, headers={"Location": "/v1/messages"})

    async with _http._build(transport=httpx.MockTransport(loop)) as client:
        with pytest.raises(httpx.TooManyRedirects):
            await client.post("https://api.provider.test/v1/messages", content=_BODY)
        assert len(seen) == client.max_redirects + 1


@pytest.mark.asyncio
async def test_the_three_shared_clients_are_the_factory_s(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a shared client is built beside the factory, as a class of the
    library that follows a redirect to any address."""
    monkeypatch.setattr(_http, "_client", None)
    monkeypatch.setattr(_http, "_model_client", None)
    monkeypatch.setattr(_http, "_ca_clients", {})
    clients = [_http.get_client(), _http.get_model_client(), _http.get_ca_client(certifi.where())]
    try:
        assert len({id(c) for c in clients}) == 3
        assert all(type(c) is _http._ProviderClient for c in clients)
    finally:
        await _http.aclose()


async def _discovery() -> Any:
    return await machines._jwks_uri("https://issuer.test")


async def _coverage() -> Any:
    source = HttpCoverageSource(
        "https://coverage.test",
        user="reader",
        password="made-up",
        database="ci",
        timeout_s=5.0,
        connect_timeout_s=5.0,
    )
    return await source.rows("SELECT 1 AS n", {})


# Senders that pass no `follow_redirects` of their own: the read, the answer of another
# host that the read would take, and how the read fails.
_NO_ARGUMENT: dict[str, tuple[Callable[[], Any], bytes, type[Exception]]] = {
    "a machine trust's discovery": (
        _discovery,
        json.dumps(
            {"issuer": "https://issuer.test", "jwks_uri": "https://elsewhere.test/keys"}
        ).encode(),
        machines._Undiscovered,
    ),
    "the coverage source": (_coverage, b'{"n": 1}\n', httpx.HTTPStatusError),
}


@pytest.mark.parametrize("sender", _NO_ARGUMENT)
@pytest.mark.asyncio
async def test_a_read_that_passes_no_redirect_argument_reads_a_redirect_to_another_origin_as_a_failed_call(
    sender: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a read through the shared client that is answered a redirect to
    another host sends a request there or takes that host's answer as its own, or when
    the coverage read reports the redirect as a status its caller tries again."""
    read, taken, error = _NO_ARGUMENT[sender]
    seen: list[httpx.Request] = []
    client = _answers(
        seen, 307, "https://elsewhere.test/answer", then=httpx.Response(200, content=taken)
    )
    monkeypatch.setattr(_http, "_client", client)
    monkeypatch.setattr(machines, "_discovered", {})
    async with client:
        with pytest.raises(error) as failed:
            await read()
    assert len(seen) == 1 and seen[0].url.host != "elsewhere.test"
    if error is httpx.HTTPStatusError:
        assert not _retry.is_retryable(failed.value)
