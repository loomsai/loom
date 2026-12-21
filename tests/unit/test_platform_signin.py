"""Platform sign-in (docs/architecture/cells.md, "Platform sign-in"): the org host hands
the deployment IdP's round trip to the cell host and takes its answer back, and under
`oidc_jit_org_mode=personal` the shared host picks the org from the router's email-to-org
index, shows a chooser, or makes the person an org of their own."""

from __future__ import annotations

import html
import json
import re
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from server.auth import (
    device,
    identity_index,
    login,
    oauth,
    oidc,
    org_host,
    platform_signin,
    scim,
    sso_links,
)
from server.auth.jwt import verify_token
from server.auth.oauth_store import token_id
from server.core import cell, org_registry
from server.core.errors import BackendUnavailableError
from server.core.secrets_at_rest import open_sealed
from server.main import attach_browser_middleware
from server.observability import metrics
from server.settings import settings
from tests.unit.oauth_store_fake import MemoryOAuthStore, oauth_app

pytestmark = pytest.mark.usefixtures("subjects_not_revoked", "auth_attempts")

OWN = "https://loom.example.test"
SUFFIX = "orgs.example.test"
ACME = f"https://acme.{SUFFIX}"
_IDP = "https://idp.example.test"
NONCE = "n" * 20


@pytest.fixture(autouse=True)
def deployment(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """A deployment serving org hosts with the env OIDC client, whose IdP signs in
    bob@acme.com (with the `hd` claim `hd`, when set) and answers every round trip it is
    sent."""
    monkeypatch.setattr(settings, "public_base_url", OWN)
    monkeypatch.setattr(settings, "org_host_suffix", SUFFIX)
    monkeypatch.setattr(settings, "auth_required", True)
    monkeypatch.setattr(settings, "oauth_enabled", True)
    monkeypatch.setattr(settings, "oauth_issuer", OWN)
    monkeypatch.setattr(settings, "oauth_login_provider", "oidc")
    monkeypatch.setattr(settings, "cors_origins", "")
    monkeypatch.setattr(settings, "cell", "")
    monkeypatch.setattr(oauth, "store", MemoryOAuthStore())
    idp: dict[str, Any] = {"email": "bob@acme.com", "hd": "", "revoked": [], "asked": []}

    async def authorize_url(*, state: str, prompt: str = "", **_: Any) -> str:
        idp["asked"].append(prompt)
        return f"{_IDP}/authorize?state={state}&prompt={prompt}"

    async def exchange(**_: Any) -> dict[str, str]:
        return {"id_token": "t", "access_token": "a", "refresh_token": "upstream"}

    async def claims(*_a: Any, **_k: Any) -> dict[str, Any]:
        hd = {"hd": idp["hd"]} if idp["hd"] else {}
        return {"email": idp["email"], "email_verified": True, "iss": _IDP, **hd}

    async def revoke(token: str, **_: Any) -> bool:
        idp["revoked"].append(token)
        return True

    monkeypatch.setattr(oidc, "build_authorize_url", authorize_url)
    monkeypatch.setattr(oidc, "check_callback_issuer", AsyncMock(return_value=True))
    monkeypatch.setattr(oidc, "exchange_code", exchange)
    monkeypatch.setattr(oidc, "verify_id_token", claims)
    monkeypatch.setattr(oidc, "with_userinfo", claims)
    monkeypatch.setattr(oidc, "revoke", revoke)
    monkeypatch.setattr(scim, "refuses_subject", AsyncMock(return_value=False))
    monkeypatch.setattr(sso_links, "attest_domain", AsyncMock())
    monkeypatch.setattr(oauth.audit, "emit", AsyncMock())

    async def roles(subject: str, org: str, roles: list[str]) -> list[str]:
        return roles

    monkeypatch.setattr(login, "refreshed_roles", roles)
    return idp


def _app() -> FastAPI:
    app = oauth_app()
    attach_browser_middleware(app)
    return app


def _client(base: str) -> TestClient:
    return TestClient(_app(), base_url=base, follow_redirects=False)


def _signs_in_as(monkeypatch: pytest.MonkeyPatch, org: str) -> list[dict[str, Any]]:
    """The verified email resolves to bob's account in `org`; the pending records asked."""
    asked: list[dict[str, Any]] = []

    async def account(email: str, pending: dict[str, Any], *_a: Any) -> login.Identity:
        asked.append(pending)
        return ("bob", org, ["bob"], ["writer"])

    monkeypatch.setattr(oauth, "_account_for", account)
    return asked


def _callback(own: TestClient, idp_url: str, **params: str) -> Any:
    state = parse_qs(urlsplit(idp_url).query)["state"][0]
    return own.get("/oauth/callback", params={"state": state, **params})


def _handed_off(org_client: TestClient, own: TestClient) -> Any:
    """An org host's SSO start through the IdP's answer: the cell host's 303 back."""
    start = org_client.get("/oauth/sso", params={"n": NONCE})
    assert start.status_code == 303
    platform = own.get(start.headers["location"])
    assert platform.status_code == 302
    return _callback(own, platform.headers["location"], code="c")


# ── the org-host hand-off ─────────────────────────────────────────────────
def test_an_org_host_start_seals_its_sign_in_and_sends_the_round_trip_to_the_cell_host(
    deployment: dict[str, Any],
) -> None:
    r = _client(ACME).get("/oauth/sso", params={"n": NONCE})
    assert r.status_code == 303
    url = urlsplit(r.headers["location"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == f"{OWN}/oauth/platform"
    query = parse_qs(url.query)
    assert query["org"] == ["acme"] and query["offline"] == ["0"]
    b = query["b"][0]
    cookie = r.headers["set-cookie"]
    assert cookie.startswith(f"loom_handoff_{b[:16]}=")
    assert "Path=/oauth/handoff" in cookie and "HttpOnly" in cookie and "SameSite=lax" in cookie
    sealed = r.cookies[f"loom_handoff_{b[:16]}"]
    started = json.loads(open_sealed(platform_signin._HANDOFF_PURPOSE, sealed) or "{}")
    assert token_id(started["binder"]) == b and started["binder"] not in r.headers["location"]
    assert started["kind"] == "dashboard" and started["tab_nonce"] == NONCE
    assert "bob" not in r.headers["location"]  # nothing of the person in a URL
    assert isinstance(oauth.store, MemoryOAuthStore)
    assert oauth.store.keeper == {}  # the start writes nothing on the server
    assert deployment["asked"] == []  # the org host itself calls no IdP


def test_the_cell_host_asks_the_idp_silently_and_once_more_when_it_needs_the_person(
    deployment: dict[str, Any], auth_attempts: Any
) -> None:
    own = _client(OWN)
    start = _client(ACME).get("/oauth/sso")
    platform = own.get(start.headers["location"])
    assert deployment["asked"] == ["none"]
    again = _callback(own, platform.headers["location"], error="login_required")
    assert again.status_code == 302 and again.headers["location"].startswith(_IDP)
    assert deployment["asked"] == ["none", ""]
    # An answer the IdP gives a second time is a refusal, counted as one.
    refused = _callback(own, again.headers["location"], error="login_required")
    assert refused.status_code == 403


@pytest.mark.parametrize(
    "query",
    [
        {"org": "acme", "b": "x" * 64},  # not a hash
        {"org": "www", "b": "a" * 64},  # a reserved name has no host
        {"org": "a.b", "b": "a" * 64},
        {"b": "a" * 64},
    ],
)
def test_the_cell_host_starts_a_round_trip_only_for_an_org_host_it_serves(
    query: dict[str, str], deployment: dict[str, Any]
) -> None:
    assert _client(OWN).get("/oauth/platform", params=query).status_code == 404
    assert deployment["asked"] == []


def test_the_cell_host_keeps_the_binder_hash_out_of_the_idps_url(
    deployment: dict[str, Any],
) -> None:
    start = _client(ACME).get("/oauth/sso")
    b = parse_qs(urlsplit(start.headers["location"]).query)["b"][0]
    platform = _client(OWN).get(start.headers["location"])
    assert platform.status_code == 302 and platform.headers["location"].startswith(_IDP)
    assert b not in platform.headers["location"]


def test_an_org_host_restart_keeps_the_binder_the_org_hosts_cookie_holds() -> None:
    pending = {"kind": "org_host", "org": "acme", "b": "ab" * 32, "offline": "1"}
    url = urlsplit(oauth.restart_url(pending))
    assert url.path == "/oauth/platform"
    assert parse_qs(url.query) == {"org": ["acme"], "b": ["ab" * 32], "offline": ["1"]}


def test_a_cell_starts_no_round_trip_for_an_org_its_registry_does_not_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(org_registry, "_loaded", True)
    monkeypatch.setattr(org_registry, "_orgs", {"acme": "active"})
    monkeypatch.setattr(org_registry, "_legacy", set())
    query = {"org": "beta", "b": "a" * 64}
    assert _client(OWN).get("/oauth/platform", params=query).status_code == 404
    assert org_host.serves("acme") and not org_host.serves("beta")


def test_the_org_host_signs_in_with_the_hd_its_cell_host_was_vouched(
    monkeypatch: pytest.MonkeyPatch, deployment: dict[str, Any]
) -> None:
    """A domain join on the org host reads the `hd` the cell host's IdP round trip
    carried, from the hand-off record."""
    deployment["hd"] = "acme.com"
    asked = _signs_in_as(monkeypatch, "acme")
    acme = _client(ACME)
    url = urlsplit(_handed_off(acme, _client(OWN)).headers["location"])
    assert acme.get(f"{url.path}?{url.query}").status_code == 302
    assert asked[0]["org"] == "acme" and asked[0]["hd"] == "acme.com"


def test_the_org_host_finishes_the_sign_in_only_with_its_own_cookie(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _signs_in_as(monkeypatch, "acme")
    acme, own = _client(ACME), _client(OWN)
    back = _handed_off(acme, own)
    assert back.status_code == 303
    url = urlsplit(back.headers["location"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == f"{ACME}/oauth/handoff"
    assert "bob" not in back.headers["location"]
    handoff = f"{url.path}?{url.query}"
    # The ticket alone: another browser, or another org's host.
    assert _client(ACME).get(handoff).status_code == 400
    assert _client(f"https://beta.{SUFFIX}").get(handoff).status_code == 400
    done = acme.get(handoff)
    assert done.status_code == 302
    assert done.headers["location"].startswith(f"/me?n={NONCE}#token=")
    token = verify_token(done.headers["location"].split("#token=")[1])
    assert (token.subject, token.org) == ("bob", "acme")
    assert asked[0]["kind"] == "dashboard" and asked[0]["org"] == "acme"
    assert acme.get(handoff).status_code == 400  # once


def test_an_org_host_refuses_an_account_of_another_org(
    monkeypatch: pytest.MonkeyPatch, deployment: dict[str, Any]
) -> None:
    _signs_in_as(monkeypatch, "beta")  # under `fixed`, the email's account anywhere
    acme = _client(ACME)
    back = _handed_off(acme, _client(OWN))
    url = urlsplit(back.headers["location"])
    r = acme.get(f"{url.path}?{url.query}")
    assert r.status_code == 403 and "another org" in r.text
    assert "upstream" in deployment["revoked"]


def test_an_org_with_its_own_connection_signs_in_on_its_host_with_no_hand_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit import org_connection_fake

    org_connection_fake.serve(monkeypatch, org_connection_fake.connection("acme"))
    r = _client(ACME).get("/oauth/sso")
    assert r.status_code == 302 and "loom_handoff_" not in r.headers.get("set-cookie", "")


def test_an_org_host_is_its_own_issuer_under_the_env_oidc_client() -> None:
    acme = _client(ACME)
    meta = acme.get("/.well-known/oauth-authorization-server").json()
    assert meta["issuer"] == ACME
    prm = acme.get("/.well-known/oauth-protected-resource").json()
    assert prm["authorization_servers"] == [ACME] and prm["resource"] == f"{ACME}/mcp"


def test_a_new_orgs_host_waits_for_its_cell_to_hold_it(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(org_registry, "_loaded", True)
    monkeypatch.setattr(org_registry, "_orgs", {})
    monkeypatch.setattr(org_registry, "_legacy", set())
    new = _client(f"https://u-abcdefghijkl.{SUFFIX}")
    r = new.get("/oauth/sso")
    assert r.status_code == 503
    assert r.headers["retry-after"] == "2" and r.headers["refresh"] == "2"
    assert new.get("/oauth/device").status_code == 421  # only the sign-in start waits
    assert _client(f"https://www.{SUFFIX}").get("/oauth/sso").status_code == 421


# ── the shared host under `personal` ─────────────────────────────────────
def _row(org: str, **kw: Any) -> dict[str, Any]:
    return {
        "org": org,
        "display_name": org.title(),
        "legacy_name": False,
        "role": "member",
        "verified": True,
        "cell": "first",
        "host": "loom.example.test",
        **kw,
    }


@pytest.fixture
def personal(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`personal` on the first cell; the index answers `rows` and the org of the email's
    domain (`domain`), and `personal_org` makes u-abcdefghijkl."""
    monkeypatch.setattr(settings, "oidc_jit_org_mode", "personal")
    monkeypatch.setattr(settings, "cell", "first")
    index: dict[str, Any] = {"rows": [], "domain": None, "made": []}

    async def lookup(email: str) -> identity_index.Reach:
        return identity_index.Reach(list(index["rows"]), index["domain"])

    async def personal_org(email: str) -> dict[str, Any]:
        index["made"].append(email)
        return {**_row("u-abcdefghijkl"), "created": len(index["made"]) == 1}

    monkeypatch.setattr(identity_index, "lookup", lookup)
    monkeypatch.setattr(identity_index, "personal_org", personal_org)
    return index


def _shared_sign_in(own: TestClient, kind: str = "dashboard") -> Any:
    start = own.get("/oauth/sso", params={"n": NONCE})
    assert start.status_code == 302
    return _callback(own, start.headers["location"], code="c")


@pytest.mark.usefixtures("personal")
def test_one_verified_org_sends_a_dashboard_to_its_host(
    personal: dict[str, Any], deployment: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    personal["rows"] = [_row("acme"), _row("beta", verified=False)]  # a password-only row
    asked = _signs_in_as(monkeypatch, "acme")
    r = _shared_sign_in(_client(OWN))
    assert r.status_code == 303 and r.headers["location"] == f"{ACME}/oauth/sso"
    assert deployment["revoked"] == ["upstream"] and asked == []  # the org host signs in


@pytest.mark.usefixtures("personal")
def test_a_legacy_org_on_this_cell_signs_in_here_within_that_org(
    personal: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    personal["rows"] = [_row("Old_Org", legacy_name=True)]
    asked = _signs_in_as(monkeypatch, "Old_Org")
    r = _shared_sign_in(_client(OWN))
    assert r.status_code == 302 and "#token=" in r.headers["location"]
    assert asked[0]["org"] == "Old_Org"


@pytest.mark.usefixtures("personal")
def test_a_legacy_org_on_another_cell_signs_in_at_that_cells_host(
    personal: dict[str, Any],
) -> None:
    personal["rows"] = [_row("Old_Org", legacy_name=True, cell="eu-2", host="eu-2.example.test")]
    r = _shared_sign_in(_client(OWN))
    assert r.status_code == 303
    assert r.headers["location"] == "https://eu-2.example.test/oauth/sso?org=Old_Org"


@pytest.mark.usefixtures("personal")
def test_no_org_makes_one_of_the_persons_own(
    personal: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    made = []
    monkeypatch.setattr(metrics, "record_jit_org_created", lambda: made.append(1))
    own = _client(OWN)
    r = _shared_sign_in(own)
    assert r.status_code == 303
    assert r.headers["location"] == f"https://u-abcdefghijkl.{SUFFIX}/oauth/sso"
    assert personal["made"] == ["bob@acme.com"] and made == [1]
    _shared_sign_in(own)  # the router answers the same org: nothing counted
    assert made == [1]


@pytest.mark.usefixtures("personal")
def test_a_mixed_case_domain_matches_the_jit_allowlist(
    personal: dict[str, Any], deployment: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "oidc_jit_email_domains", "acme.com")
    deployment["email"] = "Bob@Acme.com"
    r = _shared_sign_in(_client(OWN))
    assert r.status_code == 303 and personal["made"] == ["Bob@Acme.com"]


def test_new_orgs_keep_the_jit_domains_and_the_per_address_limit(
    personal: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "oidc_jit_email_domains", "example.org")
    r = _shared_sign_in(_client(OWN))
    assert r.status_code == 403 and personal["made"] == []
    monkeypatch.setattr(settings, "oidc_jit_email_domains", "")
    from server.auth import self_signup

    monkeypatch.setattr(self_signup, "human_signups", _Never())
    r = _shared_sign_in(_client(OWN))
    assert r.status_code == 429 and r.headers["retry-after"] == "3600"
    assert personal["made"] == []


class _Never:
    async def allow(self, key: str) -> bool:
        return False


@pytest.mark.usefixtures("personal")
def test_the_index_away_is_a_sign_in_to_retry(
    deployment: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        identity_index, "lookup", AsyncMock(side_effect=BackendUnavailableError("away"))
    )
    r = _shared_sign_in(_client(OWN))
    assert r.status_code == 503 and deployment["revoked"] == ["upstream"]


def _chooser(own: TestClient) -> tuple[Any, str]:
    page = _shared_sign_in(own)
    assert page.status_code == 200
    ticket = re.search(r'name="ticket" value="([^"]+)"', page.text)
    assert ticket is not None
    return page, ticket.group(1)


@pytest.mark.usefixtures("personal")
def test_several_orgs_or_an_invitation_show_a_chooser(personal: dict[str, Any]) -> None:
    personal["rows"] = [_row("acme"), _row("beta")]
    page, _ = _chooser(_client(OWN))
    assert "Acme" in page.text and "Beta" in page.text and "A new org" not in page.text
    assert page.headers["cache-control"] == "no-store"
    personal["rows"] = [_row("acme"), _row("gamma", role="invited", verified=False)]
    page, _ = _chooser(_client(OWN))
    assert "Gamma (invitation)" in page.text and "A new org" not in page.text
    personal["rows"] = [_row("gamma", role="invited", verified=False)]
    page, _ = _chooser(_client(OWN))
    assert "Gamma (invitation)" in page.text and "A new org of your own" in page.text


# ── verified domains under `personal` ─────────────────────────────────────
@pytest.mark.parametrize(
    ("authority", "hd", "joins"),
    [
        ("hd", "acme.com", True),
        ("hd", "", False),  # a consumer account under a work address carries no hd
        ("hd", "other.example", False),
        ("issuer", "", True),
        ("off", "acme.com", False),
    ],
)
def test_a_verified_email_at_a_claimed_domain_joins_its_org_where_the_idp_is_trusted(
    personal: dict[str, Any],
    deployment: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    authority: str,
    hd: str,
    joins: bool,
) -> None:
    monkeypatch.setattr(settings, "oidc_domain_authority", authority)
    deployment["hd"] = hd
    personal["domain"] = _row("corp", verified=False)
    r = _shared_sign_in(_client(OWN))
    assert r.status_code == 303
    if joins:
        assert r.headers["location"] == f"https://corp.{SUFFIX}/oauth/sso"
        assert personal["made"] == []
    else:  # a new org of the person's own, as with no domain org at all
        assert r.headers["location"] == f"https://u-abcdefghijkl.{SUFFIX}/oauth/sso"
        assert personal["made"] == ["bob@acme.com"]


@pytest.mark.usefixtures("personal")
def test_a_domain_join_on_this_cell_carries_the_hd_to_the_account(
    personal: dict[str, Any], deployment: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    deployment["hd"] = "acme.com"
    personal["domain"] = _row("Corp", legacy_name=True, verified=False)
    asked = _signs_in_as(monkeypatch, "Corp")
    r = _shared_sign_in(_client(OWN))
    assert r.status_code == 302 and "#token=" in r.headers["location"]
    assert (asked[0]["org"], asked[0]["hd"]) == ("Corp", "acme.com")


@pytest.mark.usefixtures("personal")
def test_a_verified_org_comes_before_the_domains_org(
    personal: dict[str, Any], deployment: dict[str, Any]
) -> None:
    deployment["hd"] = "acme.com"
    personal["rows"] = [_row("beta")]
    personal["domain"] = _row("corp", verified=False)
    r = _shared_sign_in(_client(OWN))
    assert r.status_code == 303 and r.headers["location"] == f"https://beta.{SUFFIX}/oauth/sso"


@pytest.mark.usefixtures("personal")
def test_an_invitation_offers_the_domains_org_in_place_of_a_new_one(
    personal: dict[str, Any], deployment: dict[str, Any]
) -> None:
    deployment["hd"] = "acme.com"
    personal["rows"] = [_row("gamma", role="invited", verified=False)]
    personal["domain"] = _row("corp", verified=False)
    own = _client(OWN)
    page, ticket = _chooser(own)
    assert "Gamma (invitation)" in page.text and "Corp" in page.text
    assert "A new org" not in page.text
    headers = {"Origin": OWN}
    new = own.post("/oauth/choose", data={"ticket": ticket, "decision": "new"}, headers=headers)
    assert new.status_code == 400 and personal["made"] == []
    chosen = own.post("/oauth/choose", data={"ticket": ticket, "org": "corp"}, headers=headers)
    assert chosen.status_code == 303
    assert chosen.headers["location"] == f"https://corp.{SUFFIX}/oauth/sso"
    # The domain's org already invited them: listed once.
    personal["domain"] = _row("gamma", verified=False)
    page, _ = _chooser(own)
    assert page.text.count('value="gamma"') == 1 and "A new org" not in page.text


@pytest.mark.usefixtures("personal")
def test_a_domain_org_chosen_on_this_cell_carries_the_hd_to_the_account(
    personal: dict[str, Any], deployment: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    deployment["hd"] = "acme.com"
    personal["rows"] = [_row("gamma", role="invited", verified=False)]
    personal["domain"] = _row("Corp", legacy_name=True, verified=False)
    asked = _signs_in_as(monkeypatch, "Corp")
    own = _client(OWN)
    _, ticket = _chooser(own)
    chosen = own.post(
        "/oauth/choose", data={"ticket": ticket, "org": "Corp"}, headers={"Origin": OWN}
    )
    assert chosen.status_code == 302 and "#token=" in chosen.headers["location"]
    assert (asked[0]["org"], asked[0]["hd"]) == ("Corp", "acme.com")


@pytest.mark.usefixtures("personal")
def test_the_choosers_cookie_holds_only_the_binding(personal: dict[str, Any]) -> None:
    personal["rows"] = [_row(f"org-{n:02d}") for n in range(50)]
    page, ticket = _chooser(_client(OWN))
    cookie = page.headers["set-cookie"]
    assert len(cookie.split(";")[0]) < 200
    assert "Path=/oauth/choose" in cookie and "SameSite=strict" in cookie
    assert ticket not in cookie


@pytest.mark.usefixtures("personal")
def test_a_choice_must_be_listed_bound_and_posted_once(personal: dict[str, Any]) -> None:
    personal["rows"] = [_row("acme"), _row("beta")]
    own = _client(OWN)
    _, ticket = _chooser(own)
    headers = {"Origin": OWN}
    unlisted = own.post("/oauth/choose", data={"ticket": ticket, "org": "zeta"}, headers=headers)
    assert unlisted.status_code == 400
    new = own.post("/oauth/choose", data={"ticket": ticket, "decision": "new"}, headers=headers)
    assert new.status_code == 400  # a verified org is listed: no new one is offered
    stranger = _client(OWN).post(
        "/oauth/choose", data={"ticket": ticket, "org": "acme"}, headers=headers
    )
    assert stranger.status_code == 400  # no binding cookie
    chosen = own.post("/oauth/choose", data={"ticket": ticket, "org": "acme"}, headers=headers)
    assert chosen.status_code == 303 and chosen.headers["location"] == f"{ACME}/oauth/sso"
    again = own.post("/oauth/choose", data={"ticket": ticket, "org": "acme"}, headers=headers)
    assert again.status_code == 400


@pytest.mark.usefixtures("personal")
def test_a_device_sign_in_for_an_org_of_another_cell_is_denied_with_its_address(
    personal: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    personal["rows"] = [_row("acme", cell="eu-2")]
    denied = AsyncMock()
    monkeypatch.setattr(device, "deny", denied)
    pending = {"kind": "device", "user_code": "ABCDEFGH"}
    r = _run(
        platform_signin.route_platform_sign_in("addr", pending, "bob@acme.com", {}, "upstream")
    )
    assert r.status_code == 409 and f"loom login --url {ACME}" in r.body.decode()
    denied.assert_awaited_once_with("ABCDEFGH")


@pytest.mark.usefixtures("personal")
def test_the_link_back_from_another_cell_names_the_issuer(personal: dict[str, Any]) -> None:
    personal["rows"] = [_row("acme", cell="eu-2")]
    pending = {"kind": "mcp", "redirect_uri": "http://127.0.0.1:9/cb", "mcp_state": "st"}
    r = _run(
        platform_signin.route_platform_sign_in("addr", pending, "bob@acme.com", {}, "upstream")
    )
    link = re.search(r'<a href="([^"]+)">Back to the client</a>', r.body.decode())
    assert r.status_code == 409 and link is not None
    back = html.unescape(link[1])
    issuer = _client(OWN).get("/.well-known/oauth-authorization-server").json()["issuer"]
    assert back.startswith("http://127.0.0.1:9/cb?") and issuer == OWN
    assert parse_qs(urlsplit(back).query) == {
        "error": ["access_denied"],
        "state": ["st"],
        "iss": [issuer],
    }


@pytest.fixture
def later_cell(personal: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """`personal` on cell eu-2, whose own host a device or a client is sent to: the router
    answers its lookup with its own orgs' rows alone, and it makes no personal org."""
    monkeypatch.setattr(settings, "cell", "eu-2")
    monkeypatch.setattr(cell, "is_first", lambda: False)
    monkeypatch.setattr(identity_index, "personal_org", AsyncMock(side_effect=AssertionError))
    return personal


def _later(org: str, **kw: Any) -> dict[str, Any]:
    return _row(org, cell="eu-2", host="eu-2.example.test", **kw)


def _device_sign_in(monkeypatch: pytest.MonkeyPatch) -> Any:
    """A device sign-in's callback on this cell's host, its code found."""
    monkeypatch.setattr(device, "signed_in", AsyncMock(return_value=oauth.html_page("ok", "")))
    pending = {"kind": "device", "user_code": "ABCDEFGH"}
    return _run(
        platform_signin.route_platform_sign_in("addr", pending, "bob@acme.com", {}, "upstream")
    )


def test_a_later_cell_signs_a_new_person_in_to_the_org_made_for_them(
    later_cell: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "org_host_suffix", "")  # orgs sign in on their cell's host
    later_cell["rows"] = [_later("u-abcdefghijkl", role="owner")]
    asked = _signs_in_as(monkeypatch, "u-abcdefghijkl")
    r = _shared_sign_in(_client(OWN))
    assert r.status_code == 302 and "#token=" in r.headers["location"]
    assert _device_sign_in(monkeypatch).status_code == 200
    # JIT makes the owner's account in that org, as the shared host's page promised.
    assert [p["org"] for p in asked] == ["u-abcdefghijkl", "u-abcdefghijkl"]


def test_a_later_cell_offers_its_own_orgs_and_no_new_one(
    later_cell: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    later_cell["rows"] = [_later("u-abcdefghijkl", role="owner"), _later("acme")]
    page = _device_sign_in(monkeypatch)
    assert page.status_code == 200
    text = page.body.decode()
    assert "U-Abcdefghijkl" in text and "Acme" in text and "A new org" not in text
    later_cell["rows"] = [_later("acme", role="invited", verified=False)]
    text = _device_sign_in(monkeypatch).body.decode()
    assert "Acme (invitation)" in text and "A new org" not in text


def test_a_later_cell_signs_a_domain_join_in_to_its_own_org(
    later_cell: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    later_cell["domain"] = _later("corp", verified=False)
    asked = _signs_in_as(monkeypatch, "corp")
    monkeypatch.setattr(device, "signed_in", AsyncMock(return_value=oauth.html_page("ok", "")))
    pending = {"kind": "device", "user_code": "ABCDEFGH", "hd": "acme.com"}
    vouched = {"hd": "acme.com"}
    r = _run(platform_signin.route_platform_sign_in("addr", pending, "bob@acme.com", vouched, "up"))
    assert r.status_code == 200 and asked[0]["org"] == "corp"


def test_with_no_row_a_later_cell_signs_in_within_its_orgs_and_makes_none(
    later_cell: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    asked = _signs_in_as(monkeypatch, "acme")
    r = _shared_sign_in(_client(OWN))
    assert r.status_code == 302 and "#token=" in r.headers["location"]
    assert asked[0].get("org") is None  # the cell's own orgs, as under `fixed`
    assert later_cell["made"] == []


def test_under_fixed_an_org_hosts_sign_in_reads_its_org_alone() -> None:
    assert oauth._platform_org({"kind": "dashboard", "org": "acme"}) == "acme"
    assert oauth._platform_org({"kind": "dashboard"}) == ""


def _run(coro: Any) -> Any:
    import asyncio

    return asyncio.run(coro)


def test_under_fixed_the_shared_host_reads_no_index(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(identity_index, "lookup", AsyncMock(side_effect=AssertionError))
    asked = _signs_in_as(monkeypatch, "acme")
    r = _shared_sign_in(_client(OWN))
    assert r.status_code == 302 and asked[0].get("org") is None


def test_the_sso_start_names_an_org_only_under_personal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(org_registry, "lookup", AsyncMock(return_value=_Answer("active")))
    own = _client(OWN)
    asked = _signs_in_as(monkeypatch, "acme")
    _callback(own, own.get("/oauth/sso", params={"org": "acme"}).headers["location"], code="c")
    assert asked[-1].get("org") is None  # `fixed` ignores it
    monkeypatch.setattr(settings, "oidc_jit_org_mode", "personal")
    _callback(own, own.get("/oauth/sso", params={"org": "acme"}).headers["location"], code="c")
    assert asked[-1]["org"] == "acme"
    monkeypatch.setattr(org_registry, "lookup", AsyncMock(return_value=_Answer("suspended")))
    assert own.get("/oauth/sso", params={"org": "zeta"}).status_code == 404


def test_a_cell_host_reloads_a_bounded_number_of_times_for_an_org_it_has_no_row_for(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A new org's row may arrive a moment after the shared host sends the person here,
    but another cell's org or a typo never arrives: the page stops reloading."""
    monkeypatch.setattr(settings, "oidc_jit_org_mode", "personal")
    monkeypatch.setattr(org_registry, "lookup", AsyncMock(return_value=_Answer(None)))
    own = _client(OWN)
    url, reloads = f"/oauth/sso?org=zeta&n={NONCE}", []
    for _ in range(oauth._SET_UP_RELOADS + 1):
        r = own.get(url)
        if r.status_code != 503:
            break
        delay, url = r.headers["refresh"].split("; url=")
        assert delay == "2" and r.headers["retry-after"] == "2"
        reloads.append(url)
    assert r.status_code == 404 and len(reloads) == oauth._SET_UP_RELOADS
    assert parse_qs(urlsplit(reloads[0]).query) == {"org": ["zeta"], "n": [NONCE], "w": ["1"]}
    assert own.get("/oauth/sso", params={"org": "zeta", "w": "99"}).status_code == 404
    asked = _signs_in_as(monkeypatch, "zeta")
    monkeypatch.setattr(org_registry, "lookup", AsyncMock(return_value=_Answer("active")))
    started = own.get(reloads[0])  # the row arrived: the reload signs in
    assert started.status_code == 302
    _callback(own, started.headers["location"], code="c")
    assert asked[-1]["org"] == "zeta" and asked[-1]["tab_nonce"] == NONCE


class _Answer:
    def __init__(self, state: str | None) -> None:
        self.state = state
