"""`LOOM_OIDC_BACKCHANNEL_BASE_URL`: Loom's own calls to the identity provider's
host go to another base URL, the issuer's host kept in `Host` and its scheme and
host sent as `X-Forwarded-Proto` and `X-Forwarded-Host`.

The browser still goes to the issuer (the authorization endpoint is never
rewritten), the discovery document must still name the configured issuer, a
URL on another host goes as it is, and no call follows a redirect.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from pydantic import ValidationError

from server.auth import issuer_keys, oidc
from server.settings import settings
from server.settings.catalog import AuthSettings

_ISS = "https://idp.example/oauth"
_BASE = "http://idp.internal:8080"
_REAL_CLIENT = httpx.AsyncClient


@pytest.fixture(autouse=True)
def _cfg(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "oidc_issuer", _ISS)
    monkeypatch.setattr(settings, "oidc_client_id", "loom")
    monkeypatch.setattr(settings, "oidc_client_secret", "shh")
    monkeypatch.setattr(settings, "oidc_backchannel_base_url", _BASE)
    oidc._discovery_cache.clear()
    issuer_keys.clear()


def _doc(issuer: str = _ISS, **endpoints: str) -> dict[str, Any]:
    return {
        "issuer": issuer,
        "authorization_endpoint": f"{_ISS}/authorize",
        "token_endpoint": f"{_ISS}/token",
        "jwks_uri": f"{_ISS}/jwks.json",
        "revocation_endpoint": f"{_ISS}/revoke",
        **endpoints,
    }


def _serve(monkeypatch: pytest.MonkeyPatch, respond: Any) -> list[httpx.Request]:
    """Every httpx call oidc makes answered by `respond`; the requests, as sent."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return respond(request)  # type: ignore[no-any-return]

    def client(**kw: Any) -> httpx.AsyncClient:
        assert kw.get("follow_redirects") is False
        return _REAL_CLIENT(transport=httpx.MockTransport(handler), **kw)

    monkeypatch.setattr(oidc.httpx, "AsyncClient", client)
    return seen


@pytest.mark.parametrize(
    "value",
    [
        "http://idp.internal:8080",
        "https://idp.internal",
        "http://10.0.0.7:80/",
        "http://[::1]:8080",
    ],
)
def test_a_base_of_a_host_and_port_is_taken(value: str) -> None:
    assert AuthSettings(oidc_backchannel_base_url=value).oidc_backchannel_base_url == value


@pytest.mark.parametrize(
    "value",
    [
        "idp.internal:8080",  # no scheme
        "ftp://idp.internal",
        "http://",
        "http://admin:hunter2@idp.internal",  # a credential: refused, never echoed
        "http://idp.internal/oauth",  # a path: the issuer's path is kept, never prefixed
        "http://idp.internal/?x=1",
        "http://idp.internal/#top",
        "http://idp.internal:port",
    ],
)
def test_a_base_that_is_not_one_is_refused_at_load(value: str) -> None:
    with pytest.raises(ValidationError, match="LOOM_OIDC_BACKCHANNEL_BASE_URL") as refused:
        AuthSettings(oidc_backchannel_base_url=value)
    # The rule, never the value (the loaded settings hide their inputs as well).
    assert "hunter2" not in refused.value.errors()[0]["msg"]


async def test_discovery_goes_to_the_base_and_names_the_issuers_host(monkeypatch) -> None:
    seen = _serve(monkeypatch, lambda request: httpx.Response(200, json=_doc()))
    doc = await oidc._discover()
    [request] = seen
    assert str(request.url) == f"{_BASE}/oauth/.well-known/openid-configuration"
    assert request.headers["host"] == "idp.example"
    assert request.headers["x-forwarded-proto"] == "https"
    assert request.headers["x-forwarded-host"] == "idp.example"
    # The browser still goes to the issuer.
    assert doc["authorization_endpoint"] == f"{_ISS}/authorize"
    url = await oidc.build_authorize_url(
        redirect_uri="https://loom.example/oauth/callback",
        state="s",
        nonce="n",
        code_challenge="c",
        offline=False,
    )
    assert url.startswith(f"{_ISS}/authorize?")


async def test_the_issuers_scheme_and_host_are_forwarded(monkeypatch) -> None:
    """An IdP behind a TLS-terminating proxy builds its issuer and endpoint URLs
    from the forwarded scheme and host: without them it answers `http://`."""

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("openid-configuration"):
            return httpx.Response(200, json=_doc())
        return httpx.Response(200, json={"access_token": "a", "token_type": "Bearer"})

    seen = _serve(monkeypatch, respond)
    await oidc.refresh("r")
    await oidc.revoke("r")
    assert len(seen) == 3
    for request in seen:
        assert request.headers["x-forwarded-proto"] == "https"
        assert request.headers["x-forwarded-host"] == "idp.example"
        assert "x-forwarded-port" not in request.headers


async def test_a_provider_that_builds_its_issuer_from_forwarded_headers(monkeypatch) -> None:
    """A provider behind a TLS-terminating proxy names itself from the forwarded
    scheme and host. Without them it answers `http://` URLs and discovery rejects
    the issuer; with them the discovery issuer matches and sign-in proceeds."""

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("openid-configuration"):
            scheme = request.headers.get("x-forwarded-proto", request.url.scheme)
            host = request.headers.get("x-forwarded-host", request.url.host)
            return httpx.Response(200, json=_doc(issuer=f"{scheme}://{host}/oauth"))
        return httpx.Response(200, json={"access_token": "a", "token_type": "Bearer"})

    _serve(monkeypatch, respond)
    doc = await oidc._discover()
    assert doc["issuer"] == _ISS


async def test_an_issuer_port_is_forwarded_once_inside_the_host(monkeypatch) -> None:
    """The port rides in `X-Forwarded-Host`, the form Loom's own router sends, and
    never also in `X-Forwarded-Port`, which a provider could append a second time."""
    issuer = "https://idp.example:8443/oauth"
    monkeypatch.setattr(settings, "oidc_issuer", issuer)
    seen = _serve(monkeypatch, lambda request: httpx.Response(200, json=_doc(issuer=issuer)))
    await oidc._discover()
    [request] = seen
    assert request.headers["host"] == "idp.example:8443"
    assert request.headers["x-forwarded-host"] == "idp.example:8443"
    assert request.headers["x-forwarded-proto"] == "https"
    assert "x-forwarded-port" not in request.headers


def _rebuilt_issuer(request: httpx.Request, *, appends_port: bool) -> str:
    """The issuer a provider names from the forwarded headers it is sent.

    `appends_port` is the naive reading, `<host>:<port>` whenever a port header is
    present; the other reading takes the port from the host, and from
    `X-Forwarded-Port` only when that header is sent.
    """
    host = request.headers["x-forwarded-host"]
    port = request.headers.get("x-forwarded-port")
    if port and appends_port:
        host = f"{host}:{port}"
    elif port:
        host = f"{host.partition(':')[0]}:{port}"
    return f"{request.headers['x-forwarded-proto']}://{host}/oauth"


@pytest.mark.parametrize("appends_port", [False, True])
@pytest.mark.parametrize("issuer_port", ["8443", "443"])
async def test_a_provider_rebuilds_the_issuers_port_exactly_once(
    monkeypatch, appends_port: bool, issuer_port: str
) -> None:
    issuer = f"https://idp.example:{issuer_port}/oauth"
    monkeypatch.setattr(settings, "oidc_issuer", issuer)

    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, json=_doc(issuer=_rebuilt_issuer(request, appends_port=appends_port))
        )

    _serve(monkeypatch, respond)
    doc = await oidc._discover()
    assert doc["issuer"] == issuer


async def test_the_issuer_is_still_the_configured_one(monkeypatch) -> None:
    """A document naming the base's own address as its issuer is refused: id
    tokens are checked against the issuer the browser signs in at."""
    _serve(monkeypatch, lambda request: httpx.Response(200, json=_doc(issuer=f"{_BASE}/oauth")))
    with pytest.raises(ValueError, match="discovery issuer"):
        await oidc._discover()
    assert len(oidc._discovery_cache) == 0


async def test_the_token_and_revocation_calls_go_to_the_base(monkeypatch) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("openid-configuration"):
            return httpx.Response(200, json=_doc())
        return httpx.Response(
            200, json={"access_token": "a", "token_type": "Bearer", "id_token": "idp-id"}
        )

    seen = _serve(monkeypatch, respond)
    assert await oidc.refresh("idp-refresh") == oidc.Refreshed("idp-refresh", "idp-id", "a")
    await oidc.revoke("idp-refresh")
    calls = [(str(r.url), r.headers["host"]) for r in seen[1:]]
    assert calls == [
        (f"{_BASE}/oauth/token", "idp.example"),
        (f"{_BASE}/oauth/revoke", "idp.example"),
    ]
    assert b"client_secret=shh" in seen[1].content  # the secret reaches the base alone


@pytest.mark.parametrize(("status", "accepted"), [(200, True), (400, False), (503, False)])
async def test_revoke_says_whether_the_identity_provider_accepted(
    monkeypatch, status: int, accepted: bool
) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("openid-configuration"):
            return httpx.Response(200, json=_doc())
        return httpx.Response(status)

    _serve(monkeypatch, respond)
    assert await oidc.revoke("idp-refresh") is accepted


async def test_the_userinfo_read_goes_to_the_base(monkeypatch) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("openid-configuration"):
            return httpx.Response(200, json=_doc(userinfo_endpoint=f"{_ISS}/userinfo"))
        return httpx.Response(200, json={"sub": "u1", "email": "a@x.io", "email_verified": True})

    seen = _serve(monkeypatch, respond)
    claims = await oidc.with_userinfo({"sub": "u1", "email": "a@x.io"}, "at")
    assert oidc.verified_email(claims) == "a@x.io"
    request = seen[1]
    assert (str(request.url), request.headers["host"]) == (f"{_BASE}/oauth/userinfo", "idp.example")
    assert request.headers["authorization"] == "Bearer at"


async def test_an_endpoint_on_another_host_goes_as_it_is(monkeypatch) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("openid-configuration"):
            return httpx.Response(200, json=_doc(token_endpoint="https://tokens.example/t"))
        return httpx.Response(200, json={"access_token": "a", "token_type": "Bearer"})

    seen = _serve(monkeypatch, respond)
    await oidc.refresh("r")
    assert str(seen[1].url) == "https://tokens.example/t"
    assert seen[1].headers["host"] == "tokens.example"
    assert not any(name.startswith("x-forwarded-") for name in seen[1].headers)


async def test_no_call_follows_a_redirect(monkeypatch) -> None:
    moved = httpx.Response(302, headers={"location": "https://idp.example/oauth/elsewhere"})
    seen = _serve(monkeypatch, lambda request: moved)
    with pytest.raises(httpx.HTTPStatusError):
        await oidc._discover()
    assert len(seen) == 1 and len(oidc._discovery_cache) == 0

    def token_moved(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=_doc()) if "openid" in request.url.path else moved

    seen = _serve(monkeypatch, token_moved)
    with pytest.raises(oidc.UpstreamUnavailable):
        await oidc.refresh("r")
    assert len(seen) == 2


async def test_without_a_base_the_calls_go_to_the_issuer(monkeypatch) -> None:
    monkeypatch.setattr(settings, "oidc_backchannel_base_url", "")
    seen = _serve(monkeypatch, lambda request: httpx.Response(200, json=_doc()))
    await oidc._discover()
    assert str(seen[0].url) == f"{_ISS}/.well-known/openid-configuration"
    assert seen[0].headers["host"] == "idp.example"
    assert not any(name.startswith("x-forwarded-") for name in seen[0].headers)


# ── the signing keys, fetched over a real socket ──────────────────────────


class _Keys(BaseHTTPRequestHandler):
    jwks: dict[str, Any] = {}
    seen: list[tuple[str, str]] = []

    def do_GET(self) -> None:
        self.seen.append((self.path, self.headers.get("Host", "")))
        if self.path == "/oauth/jwks.json":
            body = json.dumps(self.jwks).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:  # anything else moves away
            self.send_response(302)
            self.send_header("Location", "http://elsewhere.example/oauth/jwks.json")
            self.end_headers()

    def log_message(self, *args: Any) -> None:
        pass


@pytest.fixture
def key_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Keys)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    monkeypatch.setattr(settings, "oidc_backchannel_base_url", base)
    _Keys.seen = []
    try:
        yield base
    finally:
        server.shutdown()
        server.server_close()


def _es256() -> tuple[Any, dict[str, Any]]:
    key = ec.generate_private_key(ec.SECP256R1())
    public = jwt.algorithms.ECAlgorithm.to_jwk(key.public_key(), as_dict=True)
    return key, {**public, "kid": "k1", "use": "sig", "alg": "ES256"}


async def test_the_signing_keys_come_through_the_base(key_server: str, monkeypatch) -> None:
    key, public = _es256()
    _Keys.jwks = {"keys": [public]}

    async def discover(p: Any = None) -> dict[str, Any]:
        return {**_doc(), "id_token_signing_alg_values_supported": ["ES256"]}

    monkeypatch.setattr(oidc, "_discover", discover)
    now = int(time.time())
    claims = {"iss": _ISS, "aud": "loom", "iat": now, "exp": now + 300, "nonce": "n"}
    token = jwt.encode(claims, key, algorithm="ES256", headers={"kid": "k1"})
    assert (await oidc.verify_id_token(token, nonce="n"))["iss"] == _ISS
    assert _Keys.seen == [("/oauth/jwks.json", "idp.example")]


async def test_a_signing_key_fetch_follows_no_redirect(key_server: str) -> None:
    key, _ = _es256()
    token = jwt.encode({"sub": "x"}, key, algorithm="ES256", headers={"kid": "k1"})
    with pytest.raises(issuer_keys.KeysUnavailable):
        await oidc.signing_key(oidc.env(), f"{_ISS}/moved", token)
    assert _Keys.seen == [("/oauth/moved", "idp.example")]  # asked once, never followed


async def test_a_bot_trusts_keys_never_go_through_the_base(monkeypatch) -> None:
    """A trust's https `jwks_uri` on the issuer's host is fetched from that
    address, never over the base: only the sign-in's own keys are rerouted."""
    key, public = _es256()
    built: list[tuple[str, dict[str, str]]] = []

    async def read(url: str, tenant: bool, headers: dict[str, str]) -> dict[str, Any]:
        built.append((url, headers))
        return issuer_keys.keys_of({"keys": [public]})

    monkeypatch.setattr(issuer_keys, "_read", read)
    token = jwt.encode({"sub": "x"}, key, algorithm="ES256", headers={"kid": "k1"})
    # As `machines` asks for a trust's keys, then as a sign-in asks for its own.
    assert await issuer_keys.key_for(f"{_ISS}/jwks.json", "k1", sign_in=False) is not None
    assert await oidc.signing_key(oidc.env(), f"{_ISS}/jwks.json", token) is not None
    assert built == [
        (f"{_ISS}/jwks.json", {}),
        (
            f"{_BASE}/oauth/jwks.json",
            {
                "Host": "idp.example",
                "X-Forwarded-Proto": "https",
                "X-Forwarded-Host": "idp.example",
            },
        ),
    ]
