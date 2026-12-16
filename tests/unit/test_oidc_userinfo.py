"""`oidc.with_userinfo`: a thin ID token completed from the provider's UserInfo endpoint.

In the code flow a provider may serve `email_verified` and `groups` only at UserInfo
(OpenID Connect Core 5.4). Loom reads it only when the verified ID token lacks one of
them and names a subject, and takes the reply only for that `sub`: UserInfo's `email`
and `email_verified` together where the ID token has no `email_verified`, and `groups`
where it has none. Sign-in and the platform-admin refresh check both read it, with the
access token issued beside the ID token. At sign-in, UserInfo being away costs only the
group when the ID token verifies its own email.
"""

from __future__ import annotations

import time
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import Response

from server.auth import login, oauth, oidc
from server.auth.jwt import verify_token
from server.settings import settings
from tests.unit.oauth_store_fake import MemoryOAuthStore

pytestmark = pytest.mark.usefixtures("subjects_not_revoked", "auth_attempts")

_ISS = "https://idp.example.com"
_USERINFO = f"{_ISS}/userinfo"
_REAL_CLIENT = httpx.AsyncClient
_THIN = {"sub": "u1", "email": "ada@example.com", "name": "Ada"}  # no email_verified, no groups


@pytest.fixture(autouse=True)
def _provider(monkeypatch: pytest.MonkeyPatch) -> None:
    async def doc(p: Any = None) -> dict[str, Any]:
        return {
            "authorization_endpoint": f"{_ISS}/authorize",
            "userinfo_endpoint": _USERINFO,
            "scopes_supported": ["openid", "email", "profile", "offline_access"],
        }

    monkeypatch.setattr(oidc, "_discover", doc)
    monkeypatch.setattr(settings, "oidc_issuer", _ISS)
    monkeypatch.setattr(settings, "oidc_backchannel_base_url", "")
    monkeypatch.setattr(settings, "oidc_platform_admin_group", "admins")


def _userinfo(monkeypatch: pytest.MonkeyPatch, respond: Any) -> list[httpx.Request]:
    """Every UserInfo read answered by `respond`; the requests, as sent."""
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return respond(request)  # type: ignore[no-any-return]

    def client(**kw: Any) -> httpx.AsyncClient:
        return _REAL_CLIENT(transport=httpx.MockTransport(handler), **kw)

    monkeypatch.setattr(oidc.httpx, "AsyncClient", client)
    return seen


def _answer(**claims: Any) -> Any:
    return lambda request: httpx.Response(200, json=claims)


async def test_a_thin_id_token_takes_email_verified_and_groups_from_userinfo(monkeypatch) -> None:
    seen = _userinfo(
        monkeypatch,
        _answer(sub="u1", email="ada@example.com", email_verified=True, groups=["admins"]),
    )
    claims = await oidc.with_userinfo(dict(_THIN), "at-1")
    [request] = seen
    assert str(request.url) == _USERINFO
    assert request.headers["authorization"] == "Bearer at-1"
    assert oidc.verified_email(claims) == "ada@example.com"
    assert oidc.in_platform_admin_group(claims)


@pytest.mark.parametrize(
    "reply",
    [
        {"sub": "u2", "email": "ada@example.com", "email_verified": True},  # another subject
        {"email": "ada@example.com", "email_verified": True},  # no subject
        ["not", "claims"],
    ],
)
async def test_a_reply_that_is_not_the_subjects_claims_is_ignored(monkeypatch, reply: Any) -> None:
    _userinfo(monkeypatch, lambda request: httpx.Response(200, json=reply))
    claims = await oidc.with_userinfo(dict(_THIN), "at-1")
    assert claims == _THIN
    assert oidc.verified_email(claims) == ""  # still unverified: the sign-in is refused


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(401, json={"error": "invalid_token"}),
        httpx.Response(200, text="eyJhbGciOiJSUzI1NiJ9.e30.c2ln"),  # a signed (JWT) reply
        httpx.Response(302, headers={"location": "https://elsewhere.example/"}),
    ],
)
async def test_a_refused_or_unreadable_read_leaves_the_claims(monkeypatch, response) -> None:
    _userinfo(monkeypatch, lambda request: response)
    assert await oidc.with_userinfo(dict(_THIN), "at-1") == _THIN


def _unreachable(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("provider")


@pytest.mark.parametrize(
    "respond",
    [
        lambda request: httpx.Response(503),
        lambda request: httpx.Response(429, headers={"retry-after": "1"}),  # throttled
        _unreachable,
    ],
)
async def test_a_userinfo_outage_raises_provider_away(monkeypatch, respond) -> None:
    _userinfo(monkeypatch, respond)
    with pytest.raises(oidc.PROVIDER_AWAY):
        await oidc.with_userinfo(dict(_THIN), "at-1")


@pytest.mark.parametrize(
    ("claims", "group"),
    [
        ({**_THIN, "email_verified": True, "groups": ["admins"]}, "admins"),
        ({**_THIN, "email_verified": True}, ""),  # groups are not asked for
    ],
)
async def test_nothing_is_read_when_nothing_is_missing(
    monkeypatch, claims: dict[str, Any], group: str
) -> None:
    seen = _userinfo(monkeypatch, _answer(sub="u1", email_verified=True))
    monkeypatch.setattr(settings, "oidc_platform_admin_group", group)
    assert await oidc.with_userinfo(dict(claims), "at-1") == claims
    assert seen == []


async def test_an_id_token_without_a_subject_sends_no_read(monkeypatch) -> None:
    seen = _userinfo(monkeypatch, _answer(sub="u1", email_verified=True))
    assert await oidc.with_userinfo({"email": "ada@example.com"}, "at-1") == {
        "email": "ada@example.com"
    }
    assert seen == []


async def test_a_provider_without_the_endpoint_leaves_the_claims(monkeypatch) -> None:
    async def doc(p: Any = None) -> dict[str, Any]:
        return {"authorization_endpoint": f"{_ISS}/authorize"}

    seen = _userinfo(monkeypatch, _answer(sub="u1", email_verified=True))
    monkeypatch.setattr(oidc, "_discover", doc)
    assert await oidc.with_userinfo(dict(_THIN), "at-1") == _THIN
    assert seen == []


async def test_userinfo_never_replaces_what_the_id_token_asserts(monkeypatch) -> None:
    # The ID token vouches for its own email; UserInfo only adds the groups it lacked.
    _userinfo(
        monkeypatch,
        _answer(sub="u1", email="eve@example.com", email_verified=False, groups=["admins"]),
    )
    verified = {**_THIN, "email_verified": True}
    claims = await oidc.with_userinfo(dict(verified), "at-1")
    assert oidc.verified_email(claims) == "ada@example.com"
    assert claims["groups"] == ["admins"]


async def test_userinfo_never_replaces_the_id_tokens_own_groups(monkeypatch) -> None:
    # Okta's org server: the ID token lists the groups, UserInfo is read for email_verified.
    _userinfo(
        monkeypatch,
        _answer(sub="u1", email="ada@example.com", email_verified=True, groups=["admins"]),
    )
    claims = await oidc.with_userinfo({**_THIN, "groups": ["staff"]}, "at-1")
    assert oidc.verified_email(claims) == "ada@example.com"
    assert claims["groups"] == ["staff"]
    assert not oidc.in_platform_admin_group(claims)


async def test_an_id_token_that_says_unverified_stays_unverified(monkeypatch) -> None:
    seen = _userinfo(
        monkeypatch, _answer(sub="u1", email="ada@example.com", email_verified=True, groups=[])
    )
    claims = await oidc.with_userinfo({**_THIN, "email_verified": False}, "at-1")
    assert len(seen) == 1  # read for the groups alone
    assert oidc.verified_email(claims) == ""


async def test_userinfo_verifies_only_the_address_it_names(monkeypatch) -> None:
    # email and email_verified come from one place, never one address with another's flag.
    _userinfo(monkeypatch, _answer(sub="u1", email="ada@new.example.com", email_verified=True))
    claims = await oidc.with_userinfo(dict(_THIN), "at-1")
    assert oidc.verified_email(claims) == "ada@new.example.com"


async def test_an_address_without_a_flag_verifies_nothing(monkeypatch) -> None:
    _userinfo(monkeypatch, _answer(sub="u1", email="ada@example.com"))
    claims = await oidc.with_userinfo(dict(_THIN), "at-1")
    assert oidc.verified_email(claims) == ""


async def test_a_flag_without_an_address_verifies_nothing(monkeypatch) -> None:
    _userinfo(monkeypatch, _answer(sub="u1", email_verified=True))
    claims = await oidc.with_userinfo(dict(_THIN), "at-1")
    assert oidc.verified_email(claims) == ""  # never the ID token's address


class _Req:
    """A callback from the browser that started a sign-in of `kind` (its cookie set)."""

    client = None  # no peer address

    def __init__(self, kind: str = "dashboard") -> None:
        pending = {"kind": kind, "nonce": "n", "code_verifier": "v", "state": "s"}
        self.query_params = {"code": "c", "state": "s"}
        self.cookies = {
            oauth._state_cookie("s"): oauth.seal_pending(pending | {"exp": int(time.time()) + 600})
        }


def _sign_in(
    monkeypatch: pytest.MonkeyPatch, claims: dict[str, Any], **tokens: str
) -> dict[str, Any]:
    """The provider answers the code with an access token (and `tokens`), its ID token
    verifies to `claims`, and the account is a writer's. Returns what the account lookup
    saw: the `email` it was asked for."""
    signed_in: dict[str, Any] = {}

    async def exchange(**_k: Any) -> dict[str, str]:
        return {"id_token": "t", "access_token": "at-1", "token_type": "Bearer", **tokens}

    async def verified(*_a: Any, **_k: Any) -> dict[str, Any]:
        return dict(claims)

    async def account(email: str, *_a: Any) -> login.Identity:
        signed_in["email"] = email
        return ("ada", "acme", ["ada"], ["writer"])

    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    monkeypatch.setattr(oidc, "exchange_code", exchange)
    monkeypatch.setattr(oidc, "verify_id_token", verified)
    monkeypatch.setattr(oauth, "_account_for", account)
    monkeypatch.setattr(oauth.scim, "refuses_subject", AsyncMock(return_value=False))
    monkeypatch.setattr(oauth.sso_links, "attest_domain", AsyncMock())
    monkeypatch.setattr(oauth.audit, "emit", AsyncMock())
    return signed_in


@pytest.mark.parametrize("kind", ["dashboard", "mcp"])
async def test_a_thin_id_tokens_person_signs_in_with_the_userinfo_claims(
    monkeypatch, kind: str
) -> None:
    seen = _userinfo(
        monkeypatch,
        _answer(sub="u1", email="ada@example.com", email_verified=True, groups=["admins"]),
    )
    signed_in = _sign_in(monkeypatch, _THIN)

    async def connect(_p: Any, identity: login.Identity, *_a: Any, **_k: Any) -> Response:
        signed_in["roles"] = identity[3]
        return Response(status_code=302)

    monkeypatch.setattr(oauth, "_connect_consent", connect)
    resp = await oauth.oidc_callback(_Req(kind))  # type: ignore[arg-type]
    assert resp.status_code == 302
    if kind == "dashboard":
        token = verify_token(resp.headers["location"].split("#token=")[1])
        signed_in["roles"] = [r.name.lower() for r in token.roles]
    assert signed_in == {"email": "ada@example.com", "roles": ["platform_admin"]}
    assert [r.headers["authorization"] for r in seen] == ["Bearer at-1"]  # the exchange's own


async def test_a_userinfo_outage_at_sign_in_answers_unavailable_and_revokes(monkeypatch) -> None:
    # The code is spent: the page starts a fresh sign-in, the provider's refresh token is
    # revoked, and no failed sign-in is counted against the person.
    _userinfo(monkeypatch, lambda request: httpx.Response(503))
    _sign_in(monkeypatch, _THIN, refresh_token="r1")
    revoked: list[str] = []

    async def revoke(token: str, **kw: Any) -> None:
        revoked.append(token)

    counted = AsyncMock()
    monkeypatch.setattr(oidc, "revoke", revoke)
    monkeypatch.setattr(oauth.Attempts, "record", counted)  # frozen: patched on the class
    page = await oauth.oidc_callback(_Req())  # type: ignore[arg-type]
    assert page.status_code == 503 and b'href="/me?sign_in=sso"' in page.body
    assert revoked == ["r1"]
    counted.assert_not_awaited()


async def test_a_userinfo_outage_at_sign_in_costs_only_the_group_of_a_verified_email(
    monkeypatch,
) -> None:
    # Read only for the group: the person signs in on the ID token's own claims, as a writer.
    seen = _userinfo(monkeypatch, lambda request: httpx.Response(503))
    _sign_in(monkeypatch, {**_THIN, "email_verified": True})
    counted = AsyncMock()
    monkeypatch.setattr(oauth.Attempts, "record", counted)  # frozen: patched on the class
    resp = await oauth.oidc_callback(_Req())  # type: ignore[arg-type]
    assert resp.status_code == 302
    token = verify_token(resp.headers["location"].split("#token=")[1])
    assert [r.name.lower() for r in token.roles] == ["writer"]
    assert len(seen) == 1
    counted.assert_not_awaited()


async def test_a_userinfo_outage_at_refresh_retries_rather_than_ending_the_role(
    monkeypatch,
) -> None:
    _userinfo(monkeypatch, lambda request: httpx.Response(503))

    async def thin(_t: str, **kw: Any) -> dict[str, Any]:
        return dict(_THIN)

    monkeypatch.setattr(oidc, "verify_id_token_without_nonce", thin)
    grant = {"roles": ["platform_admin"], "verified_email": "ada@example.com"}
    with pytest.raises(oidc.PROVIDER_AWAY):
        await oauth._still_in_group(grant, oidc.env(), "t", "at-2")  # type: ignore[arg-type]


async def test_a_refresh_reads_the_group_with_the_access_token_issued_beside_it(
    monkeypatch,
) -> None:
    seen = _userinfo(
        monkeypatch,
        _answer(sub="u1", email="ada@example.com", email_verified=True, groups=["admins"]),
    )

    async def thin(_t: str, **kw: Any) -> dict[str, Any]:
        return dict(_THIN)

    monkeypatch.setattr(oidc, "verify_id_token_without_nonce", thin)
    grant = {"roles": ["platform_admin"], "verified_email": "ada@example.com"}
    assert await oauth._still_in_group(grant, oidc.env(), "t", "at-2")  # type: ignore[arg-type]
    assert [r.headers["authorization"] for r in seen] == ["Bearer at-2"]
