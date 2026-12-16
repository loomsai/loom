"""`memory.history` under the Postgres authority lists the versions the authority's
journal holds: a version ClickHouse alone holds (a commit a failover lost) is read
around, so the versions on either side of it are compared with each other."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.core import pg
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_temporal import MemoryHistoryInput
from server.memory.app import curation
from server.memory.app.past_time import HistoryGuard
from server.memory.app.search import pg_validation
from server.memory.store import history, pg_memory
from server.memory.store.history import HistoryVersion

pytestmark = pytest.mark.asyncio

_MID = "6f1f0a52-6f5b-4f0c-9d5e-0d4b8f1f2a10"
_INPUT = MemoryHistoryInput(org="o", namespace="n", agent="a", memory_key="k")


def _version(version: int, next_version: int | None = None) -> HistoryVersion:
    return HistoryVersion.from_row(
        {
            "memory_id": _MID,
            "version": version,
            "value": f"text {version}",
            "agent": "a",
            "confidence": 1.0,
            "source_trace": "",
            "created_at": datetime(2026, 1, 2, tzinfo=UTC),
            "_next": next_version,
        }
    )


async def test_no_version_is_lost_on_the_clickhouse_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _held(*_: Any) -> set[tuple[str, int]]:
        raise AssertionError("the journal is read only under the Postgres authority")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(pg_memory, "held_revisions", _held)
    assert await curation._lost_versions(_INPUT, [_version(3)]) == []


async def test_a_version_the_journal_does_not_hold_is_lost(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[Any] = []

    async def _held(*args: Any) -> set[tuple[str, int]]:
        asked.append(args)
        return {(_MID, 3)}

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "held_revisions", _held)
    assert await curation._lost_versions(_INPUT, [_version(9), _version(3)]) == [(_MID, 9)]
    # One statement for the page, each version with its row's identity.
    assert asked == [("o", "n", "k", [(_MID, "a", "-", "-", 9), (_MID, "a", "-", "-", 3)])]
    asked.clear()
    assert await curation._lost_versions(_INPUT, []) == []
    assert asked == []


async def test_the_history_reads_again_without_a_lost_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClickHouse lists versions 9 and 3 and the journal holds 3 alone: the page is read
    again without 9 and lists 3 as the newest version, its period open. A handler that
    only hid 9 would end the period of 3 at the lost commit."""
    reads: list[list[tuple[str, int]]] = []

    async def _list(*_: Any, without: Any = (), **__: Any) -> list[HistoryVersion]:
        reads.append(list(without))
        if without:
            return [_version(3)]
        return [_version(9), _version(3, next_version=9)]

    async def _held(*_: Any) -> set[tuple[str, int]]:
        return {(_MID, 3)}

    async def _admit(*_: Any, **__: Any) -> bool:
        return False

    async def _guard(*_: Any) -> HistoryGuard:
        return HistoryGuard("k", frozenset(), {}, frozenset())

    async def _no_audit(*_: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_validation, "admit", _admit)
    monkeypatch.setattr(memory_repo, "list_history", _list)
    monkeypatch.setattr(pg_memory, "held_revisions", _held)
    monkeypatch.setattr(curation, "history_guard", _guard)
    monkeypatch.setattr(curation, "_audit_high_history", _no_audit)
    out = await curation.handle_memory_history(_INPUT)
    assert reads == [[], [(_MID, 9)]]
    assert [(r.version, r.held_for.end if r.held_for else None) for r in out.rows] == [(3, None)]
    assert out.next_cursor is None


async def test_a_run_of_lost_versions_longer_than_the_page_is_read_in_widening_passes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ClickHouse holds 600 versions above the one the journal holds, and the page asks
    for one row: each pass that finds lost versions reads as many more rows as it has
    found, up to the widest read the guards make, so the passes do not grow with the
    lost versions divided by the page size."""
    held = 3
    stored = [*range(1000, 400, -1), held]
    asked: list[int] = []

    async def _list(*_: Any, limit: int, without: Any = (), **__: Any) -> list[HistoryVersion]:
        asked.append(limit)
        gone = {version for _, version in without}
        return [_version(v) for v in stored if v not in gone][:limit]

    async def _held(*_: Any) -> set[tuple[str, int]]:
        return {(_MID, held)}

    async def _admit(*_: Any, **__: Any) -> bool:
        return False

    async def _guard(*_: Any) -> HistoryGuard:
        return HistoryGuard("k", frozenset(), {}, frozenset())

    async def _no_audit(*_: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_validation, "admit", _admit)
    monkeypatch.setattr(memory_repo, "list_history", _list)
    monkeypatch.setattr(pg_memory, "held_revisions", _held)
    monkeypatch.setattr(curation, "history_guard", _guard)
    monkeypatch.setattr(curation, "_audit_high_history", _no_audit)
    out = await curation.handle_memory_history(_INPUT.model_copy(update={"limit": 1}))
    widest = curation._HISTORY_READ_MAX + 1
    assert asked == [2, 4, 8, 16, 32, 64, 128, 256, widest, widest]
    assert [r.version for r in out.rows] == [held] and out.next_cursor is None


class _CH:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        self.calls.append((sql, params or {}))
        return []


async def test_the_history_statement_leaves_out_the_named_versions_in_both_tables() -> None:
    identity = memory_repo.Identity(org="o", namespace="n", agent="a", user_id="-", session_id="-")
    ch = _CH()
    await history.list_history(identity, "k", scope=WHOLE_NAMESPACE, ch=ch)
    await history.list_history(identity, "k", scope=WHOLE_NAMESPACE, without=[(_MID, 9)], ch=ch)
    (plain, plain_params), (sql, params) = ch.calls
    clause = "AND (memory_id, version) NOT IN {without:Array(Tuple(UUID, UInt64))}"
    # A read that names no version sends the statement it sends on ClickHouse.
    assert clause not in plain and "without" not in plain_params
    # Inside both legs of the union, under the window that compares neighbours.
    assert sql.count(clause) == 2
    assert params["without"] == [(_MID, 9)]
