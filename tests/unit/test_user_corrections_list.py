"""`memory.user_corrections.list`: an event is read by its author and the namespace's
admins only; anyone else, and a token narrowed below the namespace, reads the totals.
CH-free."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.memory.api.models_user_corrections import UserCorrectionsListInput
from server.memory.app import user_corrections
from server.memory.app import user_corrections_ops as ops
from server.memory.domain import user_corrections as uc
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

DANA = "human:dana@example.com"
EVENT = {
    "event_id": "e" * 32,
    "observed_at": datetime(2026, 11, 18, 10),
    "session_id": "S-1",
    "author": DANA,
    "subject": "package_manager",
    "claim": "npm",
    "instruction": "Use pnpm.",
    "excerpt": "no, use pnpm not npm",
    "memory_key": "package_manager",
    "served": 1,
    "stated_key": "",
    "msg_id": "S-1-t1",
    "dismissed": 0,
    "group_key": "0123456789abcdef",
}
WEEKS = [
    {"week": "2026-11-09", "turns": 30, "sessions": 3, "corrections": 2},
    {"week": "2026-11-16", "turns": 12, "sessions": 1, "corrections": 1},
]


def _ch(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    ch = (
        RecordingCH()
        .on("uniqExactIf", WEEKS)
        .on("ORDER BY observed_at DESC", [EVENT])
        .on("FROM loom.namespaces", [{"user_corrections": None}])
    )
    return ch.install(monkeypatch)


def _caller(
    monkeypatch: pytest.MonkeyPatch,
    *,
    owner: str = DANA,
    admin: bool = False,
    narrowed: bool = False,
) -> list[tuple[str, str, Any]]:
    asked: list[tuple[str, str, Any]] = []

    async def row_in_scope(org: str, namespace: str, role: Any, **kw: Any) -> bool:
        asked.append((org, namespace, role))
        return admin

    monkeypatch.setattr(ops, "row_in_scope", row_in_scope)
    monkeypatch.setattr(ops, "session_owner", lambda: owner)
    monkeypatch.setattr(ops, "request_narrowed", lambda: narrowed)
    # Every live replica runs the migration, unless a test says otherwise.
    monkeypatch.setattr(user_corrections, "every_live_replica_at", lambda migration: True)
    return asked


async def _list(**kw: Any) -> Any:
    return await ops.handle_user_corrections_list(
        UserCorrectionsListInput(org="o", namespace="n", **kw)
    )


@pytest.mark.parametrize(
    ("caller", "scope", "shown", "author"),
    [
        ({}, "mine", "own", DANA),
        ({"admin": True}, "all", "all", None),
        ({"admin": True}, "mine", "own", DANA),
        ({}, "all", "totals", None),
        ({"narrowed": True}, "mine", "totals", None),
        ({"narrowed": True, "admin": True}, "all", "totals", None),
    ],
)
async def test_list_visibility_matrix(
    monkeypatch: pytest.MonkeyPatch,
    caller: dict[str, Any],
    scope: str,
    shown: str,
    author: str | None,
) -> None:
    from server.operations.base import Role

    ch = _ch(monkeypatch)
    asked = _caller(monkeypatch, **caller)
    out = await _list(scope=scope, weeks=4, limit=20)
    assert out.shown == shown
    assert (out.corrections, out.turns) == (3, 42)  # the namespace's totals, whoever asks
    events = ch.statements("ORDER BY observed_at DESC")
    if shown == "totals":
        assert out.events == [] and events == []
    else:
        (event,) = out.events
        assert event.excerpt == EVENT["excerpt"] and event.served is True
        assert event.offer_id == uc.offer_id(EVENT["group_key"])
        (stmt,) = events
        assert ("author = {author:String}" in stmt.sql) is (author is not None)
        assert stmt.params["author"] == (author or "") and stmt.params["n"] == 20
    # Only `all` asks whether the caller administers the namespace.
    wants_admin = scope == "all" and not caller.get("narrowed")
    assert asked == ([("o", "n", Role.ADMIN)] if wants_admin else [])
    # Four ISO weeks, this one included, from a Monday at 00:00.
    (weekly,) = ch.statements("uniqExactIf")
    since = weekly.params["since"]
    assert since.weekday() == 0 and (since.hour, since.minute) == (0, 0)


async def test_counting_reflects_switches(monkeypatch: pytest.MonkeyPatch) -> None:
    _caller(monkeypatch)
    ch = _ch(monkeypatch)
    assert (await _list()).counting is True
    monkeypatch.setattr(settings, "memory_user_corrections_enabled", False)
    out = await _list()
    assert out.counting is False and out.corrections == 3  # past events still listed
    monkeypatch.setattr(settings, "memory_user_corrections_enabled", True)
    off = RecordingCH().on("uniqExactIf", []).on("ORDER BY observed_at DESC", [])
    off.on("FROM loom.namespaces", [{"user_corrections": False}]).install(monkeypatch)
    # Another replica's register reaches this one within a minute: the stored answer holds.
    assert (await _list()).counting is True and len(ch.statements("FROM loom.namespaces")) == 1
    # A register this replica serves applies here at once.
    await _turn_off(monkeypatch)
    out = await _list()
    assert out.counting is False and (out.corrections, out.turns) == (0, 0)


async def _turn_off(monkeypatch: pytest.MonkeyPatch) -> None:
    """`namespace.register(user_corrections=false)` from the namespace's owner, with every
    replica at the migration."""
    from server.auth import machines
    from server.identity.app import namespace
    from server.identity.app.namespace_autoregister import AUTO_REGISTER_TAG
    from tests.unit.test_namespace_register_preserve import _existing
    from tests.unit.test_namespace_user_corrections import _register

    async def fleet_at(ch: Any, migration: int) -> bool:
        return True

    monkeypatch.setattr(machines, "fleet_at", fleet_at)
    monkeypatch.setattr(namespace, "resolve_subject", lambda *_a, **_k: "o@x")
    stored = _existing(owner_email="o@x", tags=[AUTO_REGISTER_TAG], user_corrections=None)
    [(_, [row])] = (await _register(monkeypatch, stored, user_corrections=False)).inserts
    assert row["user_corrections"] is False


@pytest.mark.parametrize("gate", ["session_captures_off", "fleet_behind"])
async def test_counting_reads_every_gate_a_capture_does(
    monkeypatch: pytest.MonkeyPatch, gate: str
) -> None:
    """`counting` says whether a capture that declares it is counted now, so a gate that
    holds every capture back answers false too; the totals are listed either way."""
    from server.identity.app.capture_switches import USER_CORRECTIONS

    _caller(monkeypatch)
    _ch(monkeypatch)
    USER_CORRECTIONS.cache.clear()
    assert (await _list()).counting is True
    if gate == "session_captures_off":
        monkeypatch.setattr(settings, "memory_extract_session_captures", False)
    else:
        monkeypatch.setattr(user_corrections, "every_live_replica_at", lambda migration: False)
    out = await _list()
    assert out.counting is False and out.corrections == 3
