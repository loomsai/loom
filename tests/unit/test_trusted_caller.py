"""LOOM_TRUSTED_CALLERS + X-Loom-On-Behalf-Of impersonation.

The mechanism: when an authenticated request's JWT subject is on the
operator-curated LOOM_TRUSTED_CALLERS allowlist AND the request carries
an `X-Loom-On-Behalf-Of` header, the HTTP transport substitutes the
effective subject before handler dispatch. Grants resolution + memory
writes downstream see the impersonated identity; the audit trail
records the actual caller as `impersonated_by`.

These tests lock in the contract without needing a live server.
"""

from __future__ import annotations

import asyncio
import sys
import time
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any
from unittest.mock import AsyncMock, patch

import pytest

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo

import server.auth.bearer as bearer_mod
from server.core.errors import BackendTimeoutError, BackendUnavailableError, LoomServerError
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))


class _FakeRequest:
    """Minimal duck-type for the bits of Request _extract_auth touches."""

    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = headers


def _auth(subject: str = "sa:gateway"):
    from server.auth.jwt import AuthInfo, Role

    return AuthInfo(
        subject=subject,
        org="clickhouse",
        namespaces=("*",),
        roles=(Role.WRITER,),
        is_service_account=True,
    )


async def test_extract_auth_honors_obo_header_for_trusted_caller() -> None:
    """sa:gateway is on LOOM_TRUSTED_CALLERS → header replaces subject."""
    from server.transport import http as http_mod

    req = _FakeRequest(
        {
            "Authorization": "Bearer fake-token",
            "X-Loom-On-Behalf-Of": "bob@example.com",
        }
    )

    with (
        patch.object(bearer_mod, "authenticate_token", return_value=_auth("sa:gateway")),
        patch.object(http_mod.settings, "trusted_callers", "sa:gateway,sa:other"),
    ):
        out = await http_mod._extract_auth(req)  # type: ignore[arg-type]

    assert out is not None
    assert out.subject == "bob@example.com"
    assert out.impersonated_by == "sa:gateway"


async def test_extract_auth_ignores_obo_when_caller_not_trusted() -> None:
    """sa:imposter not in LOOM_TRUSTED_CALLERS → header is ignored."""
    from server.transport import http as http_mod

    req = _FakeRequest(
        {
            "Authorization": "Bearer fake-token",
            "X-Loom-On-Behalf-Of": "bob@example.com",
        }
    )

    with (
        patch.object(bearer_mod, "authenticate_token", return_value=_auth("sa:imposter")),
        patch.object(http_mod.settings, "trusted_callers", "sa:gateway"),
    ):
        out = await http_mod._extract_auth(req)  # type: ignore[arg-type]

    assert out is not None
    assert out.subject == "sa:imposter"  # unchanged
    assert out.impersonated_by == ""


async def test_extract_auth_ignores_obo_when_no_trusted_callers_configured() -> None:
    """Empty LOOM_TRUSTED_CALLERS → impersonation feature is off entirely."""
    from server.transport import http as http_mod

    req = _FakeRequest(
        {
            "Authorization": "Bearer fake-token",
            "X-Loom-On-Behalf-Of": "bob@example.com",
        }
    )

    with (
        patch.object(bearer_mod, "authenticate_token", return_value=_auth("sa:gateway")),
        patch.object(http_mod.settings, "trusted_callers", ""),
    ):
        out = await http_mod._extract_auth(req)  # type: ignore[arg-type]

    assert out is not None
    assert out.subject == "sa:gateway"
    assert out.impersonated_by == ""


async def test_extract_auth_trusted_caller_without_obo_header_is_noop() -> None:
    """Trusted caller making a normal request (no impersonation) — works as
    today; subject stays the JWT's actual sub."""
    from server.transport import http as http_mod

    req = _FakeRequest({"Authorization": "Bearer fake-token"})

    with (
        patch.object(bearer_mod, "authenticate_token", return_value=_auth("sa:gateway")),
        patch.object(http_mod.settings, "trusted_callers", "sa:gateway"),
    ):
        out = await http_mod._extract_auth(req)  # type: ignore[arg-type]

    assert out is not None
    assert out.subject == "sa:gateway"
    assert out.impersonated_by == ""


@pytest.mark.parametrize("header", ["-", " - ", "user:u-1", "unmapped:U1"])
async def test_extract_auth_refuses_a_header_that_names_no_loom_subject(header: str) -> None:
    """Fails when a trusted caller that names `-`, a grant principal or an unmapped person
    is acted for, or served as itself: the request answers 403 AUTH_INSUFFICIENT with the
    subject rule's reason."""
    from fastapi import HTTPException

    from server.core import principals
    from server.transport import http as http_mod

    req = _FakeRequest({"Authorization": "Bearer fake-token", "X-Loom-On-Behalf-Of": header})
    with (
        patch.object(bearer_mod, "authenticate_token", return_value=_auth("sa:gateway")),
        patch.object(http_mod.settings, "trusted_callers", "sa:gateway"),
        pytest.raises(HTTPException) as refused,
    ):
        await http_mod._extract_auth(req)  # type: ignore[arg-type]
    assert refused.value.status_code == 403
    reason = principals.subject_refusal(header.strip())
    assert refused.value.detail == {
        "code": "AUTH_INSUFFICIENT",
        "message": f"a trusted caller acts for a Loom subject: {reason}",
    }


def test_agent_event_carries_impersonated_by() -> None:
    """The audit row serializes the field for the agent_events column."""
    from datetime import UTC, datetime

    from server.observability.events import AgentEvent

    e = AgentEvent(
        ts=datetime.now(UTC),
        org="o",
        namespace="n",
        agent="a",
        user_id="bob@example.com",
        session_id="-",
        operation="memory.set",
        request_id="r",
        latency_ms=10,
        success=True,
        impersonated_by="sa:gateway",
    )
    row = e.to_row()
    assert row["impersonated_by"] == "sa:gateway"
    assert row["user_id"] == "bob@example.com"


# ── the subject a trusted caller acts for ─────────────────────────────────


def _acting(subject: str, org: str = "acme") -> AuthInfo:
    from server.auth.jwt import AuthInfo, Role

    return AuthInfo(
        subject=subject,
        org=org,
        namespaces=("*",),
        roles=(Role.WRITER,),
        is_service_account=True,
        impersonated_by="sa:gateway",
    )


@pytest.mark.parametrize(
    ("revoked", "header", "org"),
    [
        ("bob", "bob", "clickhouse"),
        ("\x00scim:bob", "bob", "clickhouse"),  # deprovisioned through SCIM
        ("bob", "Bob", "clickhouse"),  # grants are read case-folded
        ("Bob", "bob", "clickhouse"),  # a revocation written in another case
        ("bob", "bob@corp.com", "clickhouse"),  # the verified email tied to the handle
        ("bob", "bob@corp.com", "*"),  # an org-wide caller: spellings of the target org
    ],
)
def test_a_revoked_subject_is_not_acted_for(
    monkeypatch: pytest.MonkeyPatch, revoked: str, header: str, org: str
) -> None:
    """The gate refuses a request a trusted caller makes for a subject revoked or
    deprovisioned under any spelling its grants in the target org answer to."""
    from server.auth import authz, revocation
    from server.core import grant_cache

    async def grant_map(org_: str, subject: str) -> grant_cache.GrantMap:
        tied = {"bob@corp.com": {"bob@corp.com", "bob"}}.get(subject, {subject.lower()})
        return grant_cache.GrantMap(ranks={}, held=tuple(tied))

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(revocation, "_revoked_folded", frozenset({revoked.lower()}))
    with pytest.raises(PermissionError, match="acts for is revoked"):
        asyncio.run(authz.check_acted_for(_acting(header, org), "acme" if org == "*" else org))


def test_an_unreadable_grant_map_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.auth import authz
    from server.core import grant_cache
    from server.core.errors import BackendUnavailableError

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        raise BackendUnavailableError("grants unreadable")

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    with pytest.raises(BackendUnavailableError):
        asyncio.run(authz.check_acted_for(_acting("bob"), "acme"))


def test_a_subject_not_revoked_is_acted_for(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.auth import authz, revocation
    from server.core import grant_cache

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={}, held=(subject.lower(),))

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(revocation, "_revoked_folded", frozenset({"carol"}))
    asyncio.run(authz.check_acted_for(_acting("bob"), "acme"))  # admitted: no raise


def test_the_gate_refuses_before_provisioning_for_the_subject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request acting for a revoked subject is refused before the gate provisions
    a personal namespace for that subject."""
    from server.auth import personal_namespace, revocation
    from server.core import grant_cache
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import gates

    provisioned: list[str] = []

    async def ensure(**k: object) -> None:
        provisioned.append(str(k["subject"]))

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={}, held=(subject.lower(),))

    monkeypatch.setattr(personal_namespace, "ensure_personal_namespace_cached", ensure)
    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(revocation, "_revoked_folded", frozenset({"bob"}))
    target = gates.Target(org="acme", namespace="ns", named_namespace="ns", register_namespace="ns")
    with pytest.raises(PermissionError, match="acts for is revoked"):
        asyncio.run(
            gates.authorize(
                OPERATIONS_BY_NAME["memory.get"], _acting("Bob"), target, transport="http"
            )
        )
    assert provisioned == []


def test_a_revocation_written_in_another_case_refuses_through_the_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The lower-cased set the gate reads is rebuilt from what a revocation writes:
    `Bob` revoked here refuses acting for `bob`, with nothing patched between."""
    from server.auth import authz, revocation
    from server.core import grant_cache

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={}, held=(subject.lower(),))

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    revocation._apply_locally("Bob", None)
    with pytest.raises(PermissionError, match="acts for is revoked"):
        asyncio.run(authz.check_acted_for(_acting("bob"), "acme"))


def test_a_cutoff_revocation_does_not_refuse_acting_for_the_subject(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cutoff ends tokens issued before it; an impersonated request carries none
    of the subject's, so the subject is still acted for."""
    from server.auth import authz, revocation
    from server.core import grant_cache

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={}, held=(subject,))

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    revocation._apply_locally("bob", 2_000_000_000)
    asyncio.run(authz.check_acted_for(_acting("bob"), "acme"))


def test_an_acted_for_subject_is_checked_in_the_org_the_request_acts_in(
    monkeypatch: pytest.MonkeyPatch, _scim: set[str]
) -> None:
    """The spellings come from the org the request acts in alone: one tied to a revoked
    subject there refuses, one tied in the token's own org does not reach a request in
    another. The `platform_admin` a trusted caller holds is not the subject's (it counts
    as writer), so its request acts in its own org or is refused."""
    from dataclasses import replace

    from server.auth import authz, revocation
    from server.core import grant_cache
    from server.operations.base import Role

    read: list[str] = []

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        read.append(org)
        tied = {"bob@corp.com", "bob"} if org == "clickhouse" else {subject}
        return grant_cache.GrantMap(ranks={}, held=tuple(tied))

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(revocation, "_revoked_folded", frozenset({"bob"}))
    acting = replace(_acting("bob@corp.com", "clickhouse"), roles=(Role.PLATFORM_ADMIN,))
    # its own refusal, so the HTTP 403 adds no code-index reason to it
    with pytest.raises(authz.ActedForRefused, match="acts for is revoked"):
        asyncio.run(authz.check_acted_for(acting, "clickhouse"))
    with pytest.raises(PermissionError, match="token is for another org"):
        asyncio.run(authz.check_acted_for(acting, "acme"))
    assert read == ["clickhouse"]
    # An org-wide (`*`) caller reaches every org and is checked in the one it acts in.
    read.clear()
    asyncio.run(authz.check_acted_for(replace(acting, org="*"), "acme"))
    assert read == ["acme"]


def test_an_end_user_token_is_not_checked_as_acted_for(monkeypatch: pytest.MonkeyPatch) -> None:
    """An end user's issuer is recorded in `impersonated_by`, but the token names the
    user itself and was checked at verify: a revoked spelling of it does not refuse it
    as acted for, while the same revocation refuses a subject a trusted caller acts for."""
    from server.auth import authz, revocation
    from server.core import grant_cache

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={}, held=(subject,))

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(revocation, "_revoked_folded", frozenset({"user:u-1", "bob"}))

    asyncio.run(authz.check_acted_for(_acting("user:u-1", "acme"), "acme"))  # admitted
    with pytest.raises(PermissionError, match="acts for is revoked"):
        asyncio.run(authz.check_acted_for(_acting("bob", "acme"), "acme"))


@pytest.mark.parametrize(
    ("outright", "cutoff_on", "refused"),
    [
        ({"Bob"}, "Bob", False),  # the outright revocation became a cutoff: bob is free
        ({"Bob", "BOB"}, "Bob", True),  # another spelling stays revoked outright
    ],
)
def test_a_cutoff_on_a_revoked_key_refolds_the_snapshot(
    monkeypatch: pytest.MonkeyPatch, outright: set[str], cutoff_on: str, refused: bool
) -> None:
    from server.auth import revocation

    monkeypatch.setattr(revocation, "_revoked_jtis", frozenset(outright))
    monkeypatch.setattr(revocation, "_revoked_folded", frozenset(k.lower() for k in outright))
    monkeypatch.setattr(revocation, "_revoked_before", {})
    monkeypatch.setattr(revocation, "_recent", [])
    revocation._apply_locally(cutoff_on, 2_000_000_000)
    assert revocation.revoked_outright_any_case("bob", "") is refused


@pytest.fixture
def _scim(monkeypatch: pytest.MonkeyPatch) -> set[str]:
    """SCIM's deactivated emails; the per-process memo starts empty."""
    from server.auth import authz, scim

    gone: set[str] = set()

    async def deactivated(email: str, *, org: str = "") -> bool:
        return email in gone

    monkeypatch.setattr(scim, "deactivated", deactivated)
    authz._ENDED.clear()
    return gone


def test_an_email_scim_deactivated_is_not_acted_for_where_it_has_no_account(
    monkeypatch: pytest.MonkeyPatch, _scim: set[str]
) -> None:
    """An email granted in an org where no account of it is has no revocation of its
    own; SCIM's deactivation of it refuses acting for it there."""
    from server.auth import authz
    from server.core import grant_cache

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={}, held=(subject.lower(),))

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    asyncio.run(authz.check_acted_for(_acting("alice@corp.com", "*"), "acme"))  # admitted
    _scim.add("alice@corp.com")
    authz._ENDED.clear()
    with pytest.raises(PermissionError, match="acts for is revoked"):
        asyncio.run(authz.check_acted_for(_acting("Alice@corp.com", "*"), "acme"))


@pytest.mark.parametrize(
    ("cause", "kept"),
    [(BackendTimeoutError("scim users timed out"), True), (RuntimeError("Code: 60"), False)],
    ids=["loom-error-kept", "server-error-wrapped"],
)
def test_an_unread_scim_deactivation_refuses(
    monkeypatch: pytest.MonkeyPatch, cause: Exception, kept: bool
) -> None:
    from server.auth import authz, login, scim
    from server.core import grant_cache

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={}, held=(subject,))

    async def unreadable(email: str, *, org: str = "") -> bool:
        raise login.SignInUnavailable from cause

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(scim, "deactivated", unreadable)
    authz._ENDED.clear()
    with pytest.raises(LoomServerError) as refused:
        asyncio.run(authz.check_acted_for(_acting("alice@corp.com"), "acme"))
    if kept:
        assert refused.value is cause
    else:
        assert type(refused.value) is BackendUnavailableError


def test_a_refreshed_snapshot_folds_a_revocation_written_in_another_case(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A peer replica's `Bob` revocation, read by this one's refresh, refuses `bob`."""
    from server.auth import revocation

    class _CH:
        async def query_all(self, sql: str, **k: object) -> list[dict[str, object]]:
            return [{"jti": "Bob", "issued_before": None, "version": 1}]

    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH())
    asyncio.run(revocation.refresh())
    assert revocation.revoked_outright_any_case("bob", "")
    assert not revocation.revoked_outright_any_case("carol", "")


def _bots(active: Callable[[str], Awaitable[bool]]) -> Callable[..., Awaitable[Any]]:
    """`machines.get` over a fake that says whether an active bot holds a name."""

    async def get(name: str, **_: Any) -> Any:
        return {"name": name} if await active(name) else None

    return get


# ── the routes outside the op gate, and the gate end to end ─────────────────


@pytest.fixture
def _trusted(monkeypatch: pytest.MonkeyPatch) -> object:
    """The app's client, called with a trusted caller's token."""
    from fastapi.testclient import TestClient

    from server.core import grant_cache
    from server.main import app
    from server.transport import http as http_mod

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={}, held=(subject.lower(),))

    monkeypatch.setattr(
        bearer_mod, "authenticate_token", AsyncMock(side_effect=lambda *a, **k: _auth("sa:gateway"))
    )
    monkeypatch.setattr(http_mod.settings, "trusted_callers", "sa:gateway")
    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    return TestClient(app)


@pytest.fixture
def _bob_revoked(monkeypatch: pytest.MonkeyPatch, _trusted: object) -> object:
    """`_trusted`, with `bob` revoked outright."""
    from server.auth import revocation

    monkeypatch.setattr(revocation, "_revoked_folded", frozenset({"bob"}))
    return _trusted


_AS_BOB = {"Authorization": "Bearer fake-token", "X-Loom-On-Behalf-Of": "bob"}


def test_knowledge_upload_refuses_a_revoked_acted_for_subject(_bob_revoked: Any) -> None:
    r = _bob_revoked.post(
        "/v1/knowledge.upload",
        params={"org": "clickhouse", "namespace": "ns", "filename": "a.txt"},
        content=b"hello",
        headers=_AS_BOB,
    )
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    assert "acts for is revoked" in r.json()["detail"]["message"]


def test_knowledge_download_refuses_a_revoked_acted_for_subject(_bob_revoked: Any) -> None:
    r = _bob_revoked.get(
        "/v1/knowledge.download",
        params={"org": "clickhouse", "namespace": "ns", "source_uri": "a.txt"},
        headers=_AS_BOB,
    )
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "AUTH_INSUFFICIENT"
    assert "acts for is revoked" in r.json()["detail"]["message"]


@pytest.mark.parametrize("route", ["upload", "download"])
def test_a_document_route_refuses_a_header_that_names_no_caller(_trusted: Any, route: str) -> None:
    """Fails when the document upload or download route acts for `-`, or serves the trusted
    caller as itself: 403 AUTH_INSUFFICIENT with the subject rule's reason."""
    headers = {"Authorization": "Bearer fake-token", "X-Loom-On-Behalf-Of": "-"}
    scope = {"org": "clickhouse", "namespace": "ns"}
    if route == "upload":
        r = _trusted.post(
            "/v1/knowledge.upload",
            params={**scope, "filename": "a.txt"},
            content=b"hello",
            headers=headers,
        )
    else:
        r = _trusted.get(
            "/v1/knowledge.download", params={**scope, "source_uri": "a.txt"}, headers=headers
        )
    assert r.status_code == 403, r.text
    detail = r.json()["detail"]
    assert (detail["code"], detail["message"]) == (
        "AUTH_INSUFFICIENT",
        "a trusted caller acts for a Loom subject: a token subject may not be '-', which "
        "stands for no caller",
    )


def test_an_op_refuses_acting_for_a_tokens_own_subject(
    monkeypatch: pytest.MonkeyPatch, _trusted: Any
) -> None:
    """POST /v1/{op} acting for an `sa:` subject no bot holds (a token's own, live or
    dead): 403 AUTH_INSUFFICIENT."""
    from server.auth import machines

    async def no_bot(name: str, **_: Any) -> bool:
        return False

    monkeypatch.setattr(machines, "get", _bots(no_bot))
    r = _trusted.post(
        "/v1/memory.search",
        json={"org": "clickhouse", "namespace": "ns", "query": "q"},
        headers={"Authorization": "Bearer fake-token", "X-Loom-On-Behalf-Of": "sa:triage-a1b2c3"},
    )
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == {
        "code": "AUTH_INSUFFICIENT",
        "message": "an sa: subject is acted for only while it names an active bot or its agent",
        "reason": "subject_refused",
        "category": "auth",
        "retryable": False,
    }


def test_an_op_refuses_a_revoked_acted_for_subject_with_no_index_reason(
    monkeypatch: pytest.MonkeyPatch, _bob_revoked: Any
) -> None:
    """POST /v1/{op} with X-Loom-On-Behalf-Of: a code op the index would refuse with a
    reason answers the revoked subject's 403 alone."""
    from server.transport import access_refusal as ar

    monkeypatch.setattr(ar, "reason_fields", lambda ns: {"reason": "NO_REPO_ACCESS"})
    r = _bob_revoked.post(
        "/v1/code.search",
        json={"org": "clickhouse", "namespace": "code-x", "query": "q"},
        headers=_AS_BOB,
    )
    assert r.status_code == 403, r.text
    assert r.json()["detail"] == {
        "code": "AUTH_INSUFFICIENT",
        "message": "the subject this request acts for is revoked or deprovisioned",
        "reason": "subject_refused",
        "category": "auth",
        "retryable": False,
    }


@pytest.mark.claim_cap
@pytest.mark.parametrize(("verified", "refused"), [(False, False), (True, True)])
def test_the_acted_for_check_reads_the_held_spellings_not_every_tied_one(
    monkeypatch: pytest.MonkeyPatch, verified: bool, refused: bool
) -> None:
    """A revoked `mallory` in the grant read's `spellings` but not in its `held` (what
    `_read` answers for an unverified email; tests/unit/test_aliases_verified_email_sql.py
    runs it) does not refuse acting for carol@corp.com; in `held` too, it does."""
    from server.auth import authz, revocation
    from server.core import grant_cache

    class _CH:
        async def query_all(self, sql: str, *a: Any, **k: Any) -> list[dict[str, Any]]:
            return []

        async def query_one(self, sql: str, params: dict[str, Any], **k: Any) -> dict[str, Any]:
            tied = [params["sub"], "mallory", "carol@corp.com"]
            return {"grants": [], "spellings": tied, "held": tied if verified else tied[:1]}

    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH())
    monkeypatch.setattr(revocation, "_revoked_folded", frozenset({"mallory"}))
    grant_cache.clear()
    acting = authz.check_acted_for(_acting("carol@corp.com", "acme"), "acme")
    if refused:
        with pytest.raises(authz.ActedForRefused):
            asyncio.run(acting)
    else:
        asyncio.run(acting)


@pytest.mark.claim_cap
@pytest.mark.parametrize("key", ["acme/user:u-1@acme.example", "sa:ci@corp.example-0a1b2c"])
def test_a_stored_address_that_spells_a_subject_key_is_not_held(
    monkeypatch: pytest.MonkeyPatch, key: str
) -> None:
    """The grant read does not hold an account's stored address that spells an end
    user's revocation key or a service account's subject, so a trusted caller acts for
    the account's owner while that key alone is revoked. A held address that spells
    none refuses when it is revoked."""
    from server.auth import authz, revocation
    from server.core import grant_cache

    pairs = {"person": ["person", key], "lee": ["lee", "lee@corp.com"]}

    class _CH:
        async def query_all(self, sql: str, *a: Any, **k: Any) -> list[dict[str, Any]]:
            return []

        async def query_one(self, sql: str, params: dict[str, Any], **k: Any) -> dict[str, Any]:
            held = [params["sub"], *pairs[params["sub"]]]  # the subject, then its pair
            return {"grants": [("team-x", 2)], "spellings": held, "held": held}

    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH())
    monkeypatch.setattr(revocation, "_revoked_folded", frozenset({key, "lee@corp.com"}))
    grant_cache.clear()
    read = asyncio.run(grant_cache._read("team", "person"))
    assert read.held == ("person", "person")
    # The ranks and the spellings an invalidation reads are as the statement answers.
    assert read.ranks == {"team-x": 2} and read.spellings == frozenset({"person", key})
    asyncio.run(authz.check_acted_for(_acting("person", "team"), "team"))  # admitted
    with pytest.raises(authz.ActedForRefused):
        asyncio.run(authz.check_acted_for(_acting("lee", "team"), "team"))
    # The subject itself stays first, whatever it spells.
    pairs[key] = ["person", key]
    assert asyncio.run(grant_cache._read("team", key)).held == (key, "person")


@pytest.mark.parametrize(
    ("subject", "disabled", "refused"),
    [
        ("sa:ci", {"ci"}, True),  # the bot itself
        ("sa:ci:agent-1", {"ci"}, True),  # an agent of it, which keeps its grants
        ("SA:ci:agent-1", {"ci"}, True),  # grants are read case-folded, and so is this
        ("sa:CI:agent-1", {"ci"}, True),
        ("Sa:Ci", {"ci"}, True),
        ("sa:ci:agent-1", set(), False),  # its bot is active
        ("sa:ci", set(), False),
        # A token's own subject, which a revoke by jti or a cutoff ends without its row
        # or its grants saying so: never acted for, live or dead.
        ("sa:minted", set(), True),  # `loom mint-token --subject sa:minted`: no bot row
        ("sa:token-2026-01-02-0a1b2c3d4e5f-9f8e7d", set(), True),  # a dashboard token
        ("sa:helper-1a2b3c", set(), True),  # an agent sign-up token
        ("sa:", set(), True),
        ("sa:ghost:agent-1", set(), True),  # an agent of no bot
    ],
)
def test_a_trusted_caller_acts_only_for_an_active_bot_or_its_agents(
    monkeypatch: pytest.MonkeyPatch, subject: str, disabled: set[str], refused: bool
) -> None:
    """Of the `sa:` subjects, a trusted caller acts for an active bot and its agents only.
    A disable ends the bot's tokens with a cutoff, which does not refuse acting for a
    subject, and leaves its agents' grants: the bot's own state refuses. Any other `sa:`
    subject is a token's own, whose grants must end with the token however it ends."""
    from server.auth import authz, machines
    from server.core import grant_cache

    async def grant_map(org: str, subject_: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={"ci-agent-1": 3}, held=(subject_,))

    async def is_active(name: str, **_: Any) -> bool:
        return name == "ci" and name not in disabled

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(machines, "get", _bots(is_active))
    acting = authz.check_acted_for(_acting(subject, "acme"), "acme")
    if refused:
        with pytest.raises(authz.ActedForRefused, match="names an active bot"):
            asyncio.run(acting)
    else:
        asyncio.run(acting)


@pytest.mark.parametrize(
    ("error", "kept"),
    [
        (BackendTimeoutError("machine identities timed out"), True),
        (RuntimeError("Code: 60"), False),
    ],
    ids=["loom-error-kept", "server-error-wrapped"],
)
def test_an_unreadable_bot_refuses(
    monkeypatch: pytest.MonkeyPatch, error: Exception, kept: bool
) -> None:
    from server.auth import authz, machines
    from server.core import grant_cache

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={}, held=(subject,))

    async def unreadable(name: str, **_: Any) -> bool:
        raise error

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(machines, "get", _bots(unreadable))
    with pytest.raises(LoomServerError) as refused:
        asyncio.run(authz.check_acted_for(_acting("sa:ci", "acme"), "acme"))
    if kept:
        assert refused.value is error  # its own code and retry hint
    else:
        assert type(refused.value) is BackendUnavailableError


def test_a_remembered_answer_is_reused_until_the_grant_cache_ttl_and_read_after(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth import authz, machines
    from server.core import grant_cache
    from server.settings import settings
    from tests.unit.clock_fake import ManualClock

    clock = ManualClock(t=100.0)
    reads: list[str] = []
    disabled: set[str] = set()

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={}, held=(subject,))

    async def is_active(name: str, **_: Any) -> bool:
        reads.append(name)
        return name not in disabled

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(machines, "get", _bots(is_active))
    monkeypatch.setattr(time, "monotonic", clock.monotonic)  # the process clock
    authz._ENDED.clear()
    monkeypatch.setattr(settings, "grant_cache_ttl_seconds", 10.0)
    asyncio.run(authz.check_acted_for(_acting("sa:ci", "acme"), "acme"))
    disabled.add("ci")  # written by another process
    clock.advance(9.9)
    asyncio.run(authz.check_acted_for(_acting("sa:ci", "acme"), "acme"))  # the memo answers
    assert reads == ["ci"]
    clock.advance(0.1)
    with pytest.raises(authz.ActedForRefused):
        asyncio.run(authz.check_acted_for(_acting("sa:ci", "acme"), "acme"))
    assert reads == ["ci", "ci"]


def test_the_memo_drops_its_least_recent_entry_past_its_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.auth import authz

    reads: list[str] = []

    async def ended(key: str) -> bool:
        reads.append(key)
        return False

    monkeypatch.setattr(authz._ENDED, "_maxsize", 2)
    for name in ("a", "b", "a", "c"):
        asyncio.run(authz._remembered(("bot", name), ended))
    assert reads == ["a", "b", "c"]  # the second check of a is a hit
    assert ("bot", "a") in authz._ENDED and ("bot", "c") in authz._ENDED
    assert ("bot", "b") not in authz._ENDED


def test_a_memo_lives_its_ttl_from_its_reads_start(monkeypatch: pytest.MonkeyPatch) -> None:
    """A slow read leaves the time it took off its entry; one slower than the TTL is not
    kept, so a deactivation another process wrote still reaches this one in time."""
    from server.auth import authz
    from server.settings import settings

    now = [1000.0]

    def reading(seconds: float) -> Any:
        async def read(key: str) -> bool:
            now[0] += seconds
            return False

        return read

    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    monkeypatch.setattr(settings, "grant_cache_ttl_seconds", 10.0)
    asyncio.run(authz._remembered(("bot", "a"), reading(4.0)))
    now[0] += 5.9
    assert ("bot", "a") in authz._ENDED
    now[0] += 0.2
    assert ("bot", "a") not in authz._ENDED
    asyncio.run(authz._remembered(("bot", "b"), reading(11.0)))
    assert ("bot", "b") not in authz._ENDED


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_bot_created_or_disabled_on_this_process_takes_effect_at_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The process that creates or disables a bot drops its memo of it, and
    `machines.get` reads the real table."""
    from server.auth import authz, machines
    from server.core import grant_cache

    class _Kept(KeptCH):
        async def insert(
            self, table: str, rows: list[dict[str, Any]], settings: Any = None
        ) -> None:
            # KeptCH's JSONEachRow insert cannot fill the Map column, so the row's
            # keys and state go in as values.
            for r in rows:
                await self.execute(
                    f"INSERT INTO {table} (name, org, active, version) VALUES"
                    " ({n:String}, {o:String}, {a:UInt8}, {v:UInt64})",
                    {"n": r["name"], "o": r["org"], "a": r["active"], "v": r["version"]},
                )

    kept = _Kept(tmp_path, ddl("machine_identities"))

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={}, held=(subject,))

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(machines, "get_client", lambda: kept)
    authz._ENDED.clear()
    bot: machines.Machine = {
        "name": "ci",
        "org": "acme",
        "ns_roles": [("ci", "writer")],
        "public_keys": "",
        "issuer": "",
        "audience": "",
        "claims": {},
        "agent_claim": "",
        "jwks_uri": "",
        "max_token_s": 3600,
        "max_agents": 1000,
        "max_access_token_s": 86400,
        "platform_admin": False,
    }
    with pytest.raises(authz.ActedForRefused):  # no bot yet, and that is remembered
        asyncio.run(authz.check_acted_for(_acting("sa:ci:agent-1", "acme"), "acme"))
    asyncio.run(machines.save(bot, by="cli:root", active=True))
    asyncio.run(authz.check_acted_for(_acting("sa:ci:agent-1", "acme"), "acme"))  # remembered
    asyncio.run(machines.save(bot, by="cli:root", active=False))
    with pytest.raises(authz.ActedForRefused):
        asyncio.run(authz.check_acted_for(_acting("sa:ci:agent-1", "acme"), "acme"))


def test_a_scim_deactivation_on_this_process_refuses_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The next acted-for check reads the deactivation afresh, not the remembered answer."""
    from server.auth import authz, scim
    from server.core import grant_cache

    gone: set[str] = set()

    async def nothing(*_: Any) -> None:
        return None

    async def deactivated(email: str, *, org: str = "") -> bool:
        return email in gone

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={}, held=(subject.lower(),))

    async def write(new: dict[str, Any]) -> None:
        gone.add(new["email"].lower())

    monkeypatch.setattr(scim, "_write", write)
    monkeypatch.setattr(scim, "_audit_transition", nothing)
    monkeypatch.setattr(scim, "deactivated", deactivated)
    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    authz._ENDED.put(("scim", "alice@corp.com"), False)
    row = {"id": "u1", "email": "Alice@corp.com", "active": 1}
    asyncio.run(scim._write_audited(row, {**row, "active": 0}))
    with pytest.raises(authz.ActedForRefused):
        asyncio.run(authz.check_acted_for(_acting("alice@corp.com", "acme"), "acme"))


def test_a_read_that_started_before_a_forget_is_not_remembered(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A disable written while a read of the bot is out: the read's older answer is
    returned to its caller but not kept, so the next check reads afresh."""
    from server.auth import authz

    async def read_across_a_disable(name: str) -> bool:
        authz.forget_ended("bot", name)  # the disable lands while this read is out
        return False

    authz._ENDED.clear()
    assert asyncio.run(authz._remembered(("bot", "ci"), read_across_a_disable)) is False
    assert ("bot", "ci") not in authz._ENDED


def test_a_check_joins_a_read_in_flight_but_not_one_from_before_a_forget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Checks of one key side by side send one read, and a check cancelled meanwhile does
    not end it for the others; a check that starts after a disable written here reads
    afresh rather than join the read that may predate the disable."""
    from server.auth import authz

    reads: list[str] = []
    out = asyncio.Event()

    async def read(name: str) -> bool:
        reads.append(name)
        disabled = len(reads) > 1  # only the second read starts after the disable
        out.set()
        await asyncio.sleep(0.01)
        return disabled

    async def checks() -> tuple[bool, bool, bool]:
        first = asyncio.create_task(authz._remembered(("bot", "ci"), read))
        await out.wait()
        joined = asyncio.create_task(authz._remembered(("bot", "ci"), read))
        await asyncio.sleep(0)
        first.cancel()
        authz.forget_ended("bot", "ci")
        after = await authz._remembered(("bot", "ci"), read)
        with pytest.raises(asyncio.CancelledError):
            await first
        return await joined, after, ("bot", "ci") in authz._ENDED

    authz._ENDED.clear()
    assert asyncio.run(checks()) == (False, True, True)
    assert reads == ["ci", "ci"]


@pytest.mark.parametrize(
    ("cause", "raised"),
    [
        (BackendTimeoutError("scim_users timed out"), BackendTimeoutError),
        (ConnectionError("clickhouse is down"), BackendUnavailableError),
    ],
)
def test_a_check_that_joins_a_failed_scim_read_raises_its_own_error(
    monkeypatch: pytest.MonkeyPatch, cause: Exception, raised: type[Exception]
) -> None:
    """A provisioning decision and an acted-for check of one email share its SCIM read.
    When it fails, each raises what its own read would: the decision `SignInUnavailable`,
    which a sign-in answers, and the check the 503 under it, never a bare exception that
    answers 500. Nothing is remembered."""
    from server.auth import authz, login, scim
    from server.core import grant_cache

    reads: list[str] = []

    async def deactivated(email: str, *, org: str = "") -> bool:
        reads.append(email)
        await asyncio.sleep(0)
        raise login.SignInUnavailable("SCIM cannot be read") from cause

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={}, held=(subject, "alice@corp.com"))

    async def both() -> list[Any]:
        return await asyncio.gather(
            scim.refuses_subject("alice@corp.com", org="acme"),
            authz.check_acted_for(_acting("alice", "acme"), "acme"),
            return_exceptions=True,
        )

    monkeypatch.setattr(scim, "deactivated", deactivated)
    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    authz._ENDED.clear()
    decision, check = asyncio.run(both())
    assert reads == ["alice@corp.com"]
    assert type(decision) is login.SignInUnavailable
    assert type(check) is raised
    assert len(authz._ENDED) == 0


def test_a_bot_save_that_raised_still_refuses_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """An insert whose reply was lost may have landed, so the next check reads afresh."""
    from server.auth import authz, machines
    from server.core import grant_cache

    class _Lost:
        async def query_one(self, sql: str, params: dict[str, Any]) -> dict[str, Any]:
            return {"v": 1}  # next_version's read

        async def insert(self, table: str, rows: list[dict[str, Any]]) -> None:
            raise BackendTimeoutError("machine identities timed out")

    async def landed(name: str, **_: Any) -> bool:
        return False  # the disable landed

    async def grant_map(org: str, subject: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={}, held=(subject.lower(),))

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    authz._ENDED.put(("bot", "ci"), False)
    with pytest.raises(BackendTimeoutError):
        asyncio.run(machines.save({"name": "ci"}, by="cli:root", active=False, ch=_Lost()))  # type: ignore[typeddict-item]
    monkeypatch.setattr(machines, "get", _bots(landed))
    with pytest.raises(authz.ActedForRefused):
        asyncio.run(authz.check_acted_for(_acting("sa:ci", "acme"), "acme"))


@pytest.mark.parametrize("subject", ["sa:ci:agent-1", "SA:CI:agent-1", "sa:ci", "sa:ci:"])
def test_a_bot_revoked_outright_refuses_acting_for_its_agents(
    monkeypatch: pytest.MonkeyPatch, subject: str
) -> None:
    """An agent's token needs its bot unrevoked (`oauth`'s `subjects_revoked([trust,
    subject])`); acting for the agent does too, with the bot's row still active."""
    from server.auth import authz, machines, revocation
    from server.core import grant_cache

    async def grant_map(org: str, subject_: str) -> grant_cache.GrantMap:
        return grant_cache.GrantMap(ranks={}, held=(subject_.lower(),))

    async def still_active(name: str, **_: Any) -> bool:
        return True

    monkeypatch.setattr(grant_cache, "grant_map", grant_map)
    monkeypatch.setattr(machines, "get", _bots(still_active))
    authz._ENDED.clear()
    monkeypatch.setattr(revocation, "_revoked_folded", frozenset({"sa:ci"}))
    with pytest.raises(authz.ActedForRefused):
        asyncio.run(authz.check_acted_for(_acting(subject, "acme"), "acme"))
