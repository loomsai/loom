# ruff: noqa: F811 — the fixture is imported and named in signatures
"""The proof of a pending alias (`server.auth.alias_proof`): a sealed ticket the person's own
session asks for, a same-site form post that starts an identity provider round trip asking
for credentials, here or through an org host's hand-off, and a callback that verifies the
alias when the provider vouches for its address and signs nobody in."""

from __future__ import annotations

import time
from dataclasses import replace
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock
from urllib.parse import parse_qs, urlsplit

import pytest

from server.auth import alias_proof, alias_rows, oauth
from server.auth.alias_rows import AliasRow
from server.core.errors import GrantBusyError, PreconditionFailedError
from server.core.secrets_at_rest import seal
from server.settings import settings
from tests.unit.principals import principal
from tests.unit.test_platform_signin import (  # noqa: F401 — the fixture
    _IDP,
    ACME,
    OWN,
    _callback,
    _client,
    deployment,
)

pytestmark = pytest.mark.usefixtures("subjects_not_revoked", "auth_attempts")

PENDING = AliasRow(
    org="acme",
    person="bob",
    address="bob.second@acme.com",
    origin="admin",
    state="pending",
    entered_by="op",
    proved_at=None,
    version=1,
)


@pytest.fixture
def aliases(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """bob's one pending alias, and the proofs asked of it: verified when the email is its
    address, else left pending (`alias_rows.prove`'s answer). `refuse` makes a proof raise."""
    seen: dict[str, Any] = {"proved": [], "refuse": None}

    async def own(org: str, persons: Any) -> list[AliasRow]:
        names = {p.lower() for p in persons}
        return [PENDING] if org == PENDING.org and PENDING.person in names else []

    async def prove(org: str, person: str, alias_id: str, email: str) -> AliasRow | None:
        seen["proved"].append((org, person, alias_id, email))
        if seen["refuse"] is not None:
            raise seen["refuse"]
        if alias_id != PENDING.alias_id or email.lower() != PENDING.address:
            return None
        return replace(PENDING, state="verified", proved_at=datetime(2026, 1, 1), version=2)

    monkeypatch.setattr(alias_rows, "own", own)
    monkeypatch.setattr(alias_rows, "prove", prove)
    return seen


def _ticket() -> str:
    return alias_proof.ticket("acme", "bob", PENDING.alias_id)


def _post(client: Any, ticket: str) -> Any:
    return client.post(alias_proof.PATH, data={"ticket": ticket})


# -- the ticket -----------------------------------------------------------------------------


def test_a_ticket_opens_only_sealed_here_for_its_purpose_and_in_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sealed = _ticket()
    assert alias_proof._opened(sealed) == {
        "org": "acme",
        "person": "bob",
        "alias_id": PENDING.alias_id,
    }
    assert alias_proof._opened(sealed[:-2] + "xx") is None
    other = seal("another purpose", '{"org": "acme", "person": "bob", "alias_id": "x"}')
    assert alias_proof._opened(other) is None
    later = time.time() + alias_proof.TICKET_TTL_S + 1
    monkeypatch.setattr(alias_proof.time, "time", lambda: later)
    assert alias_proof._opened(sealed) is None


def test_only_a_persons_own_primary_session_is_a_person(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: True)
    own = dict(subject="bob", service_account=False, session_id="s1", first_party=True, issued_at=1)
    assert alias_proof.person_of(principal("viewer", **own)) == "bob"
    for change in (
        {"session_id": None},
        {"first_party": False},
        {"service_account": True},
        {"impersonated_by": "admin"},
        {"creator": "bob"},
        {"parents": ["j1"]},
        {"issued_at": None},
        {"org": "*"},
    ):
        assert alias_proof.person_of(principal("viewer", **{**own, **change})) == "", change
    assert alias_proof.person_of(None) == ""
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda self: False)
    assert alias_proof.person_of(principal("viewer", **own)) == ""


# -- the round trip -------------------------------------------------------------------------


def test_the_proof_asks_for_credentials_and_verifies_without_signing_in(
    deployment: dict[str, Any], aliases: dict[str, Any]
) -> None:
    deployment["email"] = "Bob.Second@acme.com"
    own = _client(OWN)
    started = _post(own, _ticket())
    assert started.status_code == 302 and started.headers["location"].startswith(_IDP)
    assert deployment["asked"] == ["login"]
    assert PENDING.address not in started.headers["location"]
    done = _callback(own, started.headers["location"], code="c")
    assert done.status_code == 200 and "Alias confirmed" in done.text
    assert aliases["proved"] == [("acme", "bob", PENDING.alias_id, "Bob.Second@acme.com")]
    # Nobody is signed in: no token in a redirect or a cookie, and the provider's refresh
    # token is revoked, not kept.
    assert "location" not in done.headers and "token" not in done.headers.get("set-cookie", "")
    assert "upstream" in deployment["revoked"]
    emit = oauth.audit.emit
    assert isinstance(emit, AsyncMock)
    event = emit.await_args
    assert event is not None and event.args == ("auth.alias_verified",)
    assert event.kwargs["subject"] == {"alias_id": PENDING.alias_id, "origin": "admin"}


def test_a_proof_with_jit_on_provisions_links_and_attests_nothing(
    deployment: dict[str, Any], aliases: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    """With JIT provisioning on, and an address no account holds, the callback still reaches
    no account step: none is resolved, provisioned, linked or attested."""
    from server.auth import jit, sso_links

    monkeypatch.setattr(settings, "oidc_jit_provision", True)
    monkeypatch.setattr(settings, "oidc_jit_org", "acme")

    async def never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("an alias proof reached an account step")

    for module, name in (
        (oauth, "_account_for"),
        (jit, "jit_provision_for_email"),
        (jit, "finish_unfinished_account"),
        (sso_links, "_write"),
        (sso_links, "attest_domain"),
    ):
        monkeypatch.setattr(module, name, never)
    deployment["email"] = PENDING.address
    own = _client(OWN)
    started = _post(own, _ticket())
    done = _callback(own, started.headers["location"], code="c")
    assert done.status_code == 200 and "Alias confirmed" in done.text
    assert aliases["proved"] == [("acme", "bob", PENDING.alias_id, PENDING.address)]
    assert "token" not in done.headers.get("set-cookie", "")


def test_the_providers_url_finished_in_another_browser_records_nothing(
    deployment: dict[str, Any], aliases: dict[str, Any]
) -> None:
    """The pending proof lives only in the cookie the posting browser holds, so the
    provider's URL opened in a browser without it proves nothing."""
    deployment["email"] = PENDING.address
    started = _post(_client(OWN), _ticket())
    done = _callback(_client(OWN), started.headers["location"], code="c")
    assert done.status_code >= 400 and "Alias confirmed" not in done.text
    assert aliases["proved"] == [] and deployment["revoked"] == []


def test_another_address_leaves_the_alias_pending(
    deployment: dict[str, Any], aliases: dict[str, Any]
) -> None:
    own = _client(OWN)
    started = _post(own, _ticket())
    done = _callback(own, started.headers["location"], code="c")  # the IdP signs in bob@acme.com
    assert done.status_code == 403 and "was not confirmed" in done.text
    assert alias_proof.PLACE in done.text


@pytest.mark.parametrize(
    ("refusal", "status", "words"),
    [
        (GrantBusyError("busy", retry_after_s=5), 503, "Press Confirm again in a minute."),
        (PreconditionFailedError("taken", reason=alias_rows.TAKEN), 409, "another account"),
    ],
)
def test_a_refused_proof_leaves_the_alias_pending_and_says_why(
    deployment: dict[str, Any], aliases: dict[str, Any], refusal: Exception, status: int, words: str
) -> None:
    deployment["email"] = PENDING.address
    aliases["refuse"] = refusal
    own = _client(OWN)
    started = _post(own, _ticket())
    done = _callback(own, started.headers["location"], code="c")
    assert done.status_code == status and words in done.text


def test_no_link_and_no_stale_ticket_starts_a_proof(
    deployment: dict[str, Any], aliases: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    own = _client(OWN)
    assert own.get(alias_proof.PATH).status_code == 405
    assert _post(own, "not-a-ticket").status_code == 400
    # A ticket for an alias no longer pending.
    gone = alias_proof.ticket("acme", "bob", "0" * 32)
    assert _post(own, gone).status_code == 400
    # Another org's host does not take it.
    assert _post(_client("https://beta.orgs.example.test"), _ticket()).status_code == 400
    assert deployment["asked"] == []


def test_on_an_org_host_the_hand_off_asks_for_credentials_too(
    deployment: dict[str, Any], aliases: dict[str, Any]
) -> None:
    deployment["email"] = PENDING.address
    acme, own = _client(ACME), _client(OWN)
    start = _post(acme, _ticket())
    assert start.status_code == 303
    query = parse_qs(urlsplit(start.headers["location"]).query)
    assert query["p"] == ["login"] and query["offline"] == ["0"]
    platform = own.get(start.headers["location"])
    assert platform.status_code == 302 and deployment["asked"] == ["login"]
    back = _callback(own, platform.headers["location"], code="c")
    assert back.status_code == 303
    url = urlsplit(back.headers["location"])
    assert f"{url.scheme}://{url.netloc}{url.path}" == f"{ACME}/oauth/handoff"
    done = acme.get(f"{url.path}?{url.query}")
    assert done.status_code == 200 and "Alias confirmed" in done.text
    assert aliases["proved"] == [("acme", "bob", PENDING.alias_id, PENDING.address)]


def test_a_sign_in_hand_off_still_asks_silently_and_ignores_another_prompt(
    deployment: dict[str, Any],
) -> None:
    own = _client(OWN)
    start = _client(ACME).get("/oauth/sso")
    assert "p" not in parse_qs(urlsplit(start.headers["location"]).query)
    own.get(start.headers["location"] + "&p=consent")
    assert deployment["asked"] == ["none"]


def test_a_restart_goes_back_to_the_page_and_keeps_the_hand_offs_prompt() -> None:
    assert oauth.restart_url({"kind": "alias_confirm"}) == alias_proof.PLACE
    pending = {"kind": "org_host", "org": "acme", "b": "ab" * 32, "offline": "0", "p": "login"}
    query = parse_qs(urlsplit(oauth.restart_url(pending)).query)
    assert query["p"] == ["login"]
    assert not oauth.refreshes("alias_confirm", {})
