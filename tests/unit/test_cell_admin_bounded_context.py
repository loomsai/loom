"""A cell action runs the ordinary owners inside one bounded context: the action's
deadline, a time limit and ceilings on every ClickHouse read statement."""

from __future__ import annotations

import contextvars
from datetime import datetime
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import httpx
import pytest

import server.core.ch as ch

_SELECT = "SELECT kid FROM loom.signing_keys FINAL"


def _context(action: str, arguments: dict[str, Any]) -> dict[str, Any]:
    from server.core.hashing import sha256_value

    return {
        "version": 1,
        "expected_cell": "alpha",
        "expected_deployment_id": "deploy-alpha",
        "expected_bot": "automation-alpha",
        "run_id": "a046002d-c888-4b54-852b-167f1cb8a443",
        "attempt": 1,
        "command_digest": sha256_value({"action": action, "arguments": arguments}),
    }


def test_ceilings_lower_a_read_and_leave_writes_and_other_reads_alone() -> None:
    def run() -> None:
        with ch.statement_ceilings(max_memory_usage=1000, max_result_rows=10):
            lowered = ch.statement_settings(_SELECT, {"max_memory_usage": 10**12})
            kept = ch.statement_settings(_SELECT, {"max_result_rows": 5})
            write = ch.statement_settings("INSERT INTO loom.signing_keys VALUES")
        assert lowered["max_memory_usage"] == 1000 and lowered["max_result_rows"] == 10
        assert lowered["result_overflow_mode"] == "throw"
        assert kept["max_result_rows"] == 5
        assert "max_result_rows" not in write and "max_memory_usage" not in write
        assert "max_result_rows" not in ch.statement_settings(_SELECT)

    contextvars.copy_context().run(run)


async def test_an_ordinary_owner_read_inside_a_cell_action_carries_the_ceilings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """signing_keys_list calls the ordinary `keyring.listing`; the statement it sends
    carries the route's per-statement time limit and ceilings."""
    from fastapi import FastAPI

    from server.insights.app import cell_admin_routes as routes
    from server.insights.app import cell_admin_security_actions as security
    from server.insights.app.cell_admin_auth import (
        AutomationBinding,
        VerifiedCellAdmin,
        require_cell_admin,
    )
    from tests.unit.principals import principal

    sent: list[dict[str, Any]] = []
    at = datetime(2026, 1, 1)

    class Client:
        """Answers as ClickHouse would, recording the settings the real client sends."""

        async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
            sent.append(ch.statement_settings(sql))
            return [
                {
                    "kid": "k1",
                    "algorithm": "HS256",
                    "created_at": at,
                    "activate_at": at,
                    "retired_at": None,
                }
            ]

    auth = principal("platform_admin", namespaces=(), subject="sa:automation-alpha")
    verified = VerifiedCellAdmin(
        auth, AutomationBinding("alpha", "deploy-alpha", "automation-alpha", "A" * 43)
    )
    monkeypatch.setattr(routes, "verify_automation", AsyncMock(return_value=verified))
    monkeypatch.setattr(routes.audit, "emit_strict", AsyncMock(return_value="f" * 64))
    monkeypatch.setattr(security, "get_client", Client)
    app = FastAPI()
    app.include_router(routes.cell_admin_router)
    app.dependency_overrides[require_cell_admin] = lambda: auth
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="https://cell.example"
    ) as client:
        response = await client.post(
            "/v1/admin/cell.signing_keys_list",
            json={"context": _context("signing_keys_list", {})},
        )
    assert response.status_code == 200, response.text
    assert response.json()["result"]["keys"][0]["kid"] == "k1"
    (settings,) = sent
    assert settings["max_execution_time"] == routes.STATEMENT_TIMEOUT_S
    for name, ceiling in routes.STATEMENT_CEILINGS.items():
        assert settings[name] == ceiling
    assert settings["read_overflow_mode"] == settings["result_overflow_mode"] == "throw"


@pytest.mark.parametrize("revoked", ["none", "subject", "owed-token"])
async def test_the_registered_bot_is_read_through_the_ordinary_owners(
    monkeypatch: pytest.MonkeyPatch, revoked: str
) -> None:
    from fastapi import HTTPException

    from server.auth import machines, revocation
    from server.insights.app import cell_admin_auth

    auth = SimpleNamespace(
        subject="sa:automation-alpha", token_id="token-1", org="acme", issued_at=100
    )
    _, public = machines.generate_key()
    machine = {
        "name": "automation-alpha",
        "org": "acme",
        "ns_roles": [],
        "public_keys": machines.public_jwks(public),
        "issuer": "",
        "audience": "",
        "claims": {},
        "agent_claim": "",
        "jwks_uri": "",
        "max_token_s": 3600,
        "max_agents": 0,
        "max_access_token_s": 60,
        "platform_admin": True,
    }
    asked: list[Any] = []

    async def get(name: str) -> dict[str, Any]:
        asked.append(name)
        return machine

    async def subjects_revoked(subjects: list[str], *, issued_at: int, org: str) -> bool:
        asked.append((tuple(subjects), issued_at))
        return revoked == "subject"

    async def revoked_outright(jti: str) -> bool:
        asked.append(jti)
        return revoked == "owed-token" and jti == "token-1"

    monkeypatch.setattr(cell_admin_auth, "_principal", lambda value: value)
    monkeypatch.setattr(cell_admin_auth, "_security_fresh", lambda value: None)
    monkeypatch.setattr(cell_admin_auth, "_live_cell", lambda: ("alpha", "deploy-alpha"))
    monkeypatch.setattr(machines, "get", get)
    monkeypatch.setattr(revocation, "subjects_revoked", subjects_revoked)
    monkeypatch.setattr(revocation, "revoked_outright", revoked_outright)
    if revoked != "none":
        with pytest.raises(HTTPException) as refused:
            await cell_admin_auth.verify_registered_bot(auth)  # type: ignore[arg-type]
        assert refused.value.detail == {"code": "automation_revoked"}
        return
    bot = await cell_admin_auth.verify_registered_bot(auth)  # type: ignore[arg-type]
    assert (bot.cell, bot.name, len(bot.thumbprint)) == ("alpha", "automation-alpha", 43)
    assert asked[:2] == ["automation-alpha", (("sa:automation-alpha", "token-1"), 100)]


async def test_long_text_is_shortened_when_shown_not_when_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The global list reads rows through the ordinary blacklist.list; a long reason or
    author is shortened only in what the action answers."""
    from server.insights.app import cell_admin_security_actions as security
    from server.memory.store import blacklist as blacklist_repo

    row = {
        "pattern_id": "00000000-0000-4000-8000-000000000001",
        "org": "*",
        "namespace": "*",
        "pattern": "\x01" * 4096,
        "pattern_type": "substring",
        "scope": "global",
        "reason": "r" * 600,
        "created_by": "a" * 300,
        "hit_count": 0,
        "last_hit_at": None,
        "created_at": datetime(2026, 1, 1),
    }
    asked: list[dict[str, Any]] = []

    async def list_for_scope(org: str, namespace: str, **kwargs: Any) -> list[dict[str, Any]]:
        asked.append({"org": org, "namespace": namespace, **kwargs})
        return [row, {**row, "reason": "short", "created_by": "author"}]

    monkeypatch.setattr(blacklist_repo, "list_for_scope", list_for_scope)
    out = await security.blacklist_global_list(SimpleNamespace(limit=1))  # type: ignore[arg-type]
    assert asked == [{"org": "*", "namespace": "*", "scope": "global", "limit": 2}]
    (listed,) = out["rows"]
    assert listed["pattern"] == row["pattern"]
    assert listed["reason"] == "r" * 512 and listed["reason_truncated"] is True
    assert listed["created_by"] == "a" * 256 and listed["created_by_truncated"] is True
    assert out["truncated"] is True


async def test_settings_are_listed_from_the_ordinary_rows(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import settings_overrides
    from server.insights.app import cell_admin_actions as actions
    from server.insights.app import settings_changes

    base = {"env": "", "default": "", "source": "override", "live": True, "description": ""}
    refreshed = AsyncMock()
    monkeypatch.setattr(settings_overrides, "refresh", refreshed)
    monkeypatch.setattr(
        settings_overrides,
        "rows",
        lambda prefix: [
            {**base, "name": "memory_ask_recency_weight", "value": "x" * 600},
            {**base, "name": "web_workers", "value": 2, "live": False},
        ],
    )
    out = await actions.settings_list(SimpleNamespace(prefix=""))  # type: ignore[arg-type]
    refreshed.assert_awaited_once()
    (listed,) = out["settings"]
    assert listed["value"] == "x" * 512 and listed["value_truncated"] is True

    change = {
        "ts": datetime(2026, 1, 1),
        "actor": "sa:automation-alpha",
        "name": "memory_ask_recency_weight",
        "value": {"text": "y" * 3000},
        "previous": 0.25,
        "previous_source": "override",
        "cleared": False,
    }
    history = AsyncMock(return_value=[change])
    monkeypatch.setattr(settings_changes, "history", history)
    out = await actions.settings_history(  # type: ignore[arg-type]
        SimpleNamespace(name="memory_ask_recency_weight", limit=5)
    )
    history.assert_awaited_once_with("memory_ask_recency_weight", 5)
    (shown,) = out["changes"]
    assert shown["value"].startswith('{"text":"yyy') and len(shown["value"]) == 2048
    assert shown["value_truncated"] is True
    assert shown["previous"] == 0.25 and shown["previous_truncated"] is False


async def test_the_cell_action_answers_the_warning_without_source_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a cell action's answer carries a source's org, namespace or name out
    of the cell, or loses the count of the sources the warning named."""
    from server.insights.app import cell_admin_actions as actions
    from server.insights.app import settings_changes

    name = "knowledge_source_worker_copy_withhold_seconds"
    row = {"env": "", "default": 129600, "live": True, "description": ""}
    warning = {
        "code": "bound_shorter_than_turns",
        "setting": name,
        "previous": 129600,
        "previous_source": "default",
        "sources": [
            {"org": "acme", "namespace": "fleet-scout", "name": "notes", "gap_seconds": 7200},
            {"org": "acme", "namespace": "fleet-scout", "name": "wiki", "gap_seconds": 9000},
        ],
        "more": 3,
    }
    change = AsyncMock(
        return_value=({**row, "name": name, "value": 3600, "source": "override"}, [warning])
    )
    monkeypatch.setattr(settings_changes, "change", change)
    monkeypatch.setattr(
        actions, "current_auth", lambda: SimpleNamespace(subject="sa:automation-alpha")
    )
    out = await actions.settings_set(  # type: ignore[arg-type]
        SimpleNamespace(name=name, value=3600, clear=False, expected=None)
    )
    assert out["setting"]["value"] == 3600
    (answered,) = out["warnings"]
    assert answered == {**warning, "sources": [], "more": 5}
    assert "acme" not in str(out) and "fleet-scout" not in str(out)


@pytest.mark.parametrize(
    ("behind", "lifetime", "accepted"), [(1, 60, True), (20, 60, True), (0, 61, False)]
)
def test_a_cell_caps_the_token_lifetime_not_the_time_left(
    monkeypatch: pytest.MonkeyPatch, behind: int, lifetime: int, accepted: bool
) -> None:
    import time

    from fastapi import HTTPException

    from server.auth import keyring, revocation
    from server.insights.app import cell_admin_auth

    minted = int(time.time())
    auth = SimpleNamespace(issued_at=minted, expires_at=minted + lifetime)
    for module in (keyring, revocation):
        monkeypatch.setattr(module, "loaded", lambda: True)
        monkeypatch.setattr(module, "snapshot_age_seconds", lambda: 0.0)
    # This replica's clock is behind the minting replica's.
    monkeypatch.setattr(time, "time", lambda: minted - behind)
    if accepted:
        cell_admin_auth._security_fresh(auth)  # type: ignore[arg-type]
    else:
        with pytest.raises(HTTPException) as refused:
            cell_admin_auth._security_fresh(auth)  # type: ignore[arg-type]
        assert refused.value.detail == {"code": "short_token_required"}
