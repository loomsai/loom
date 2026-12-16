"""Under the Postgres authority memory.get and memory.bulk_get serve a memory's usage
counters as the head statement reads them, with its counter row, and read no
`loom.memory_usage_totals`; under the ClickHouse authority memory.get raises them to the
totals. memory.get_by_id and `readable_version` serve no counters and read no totals on
either authority."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

import server.memory.store as memory_repo
from server.auth import authz
from server.core import pg
from server.memory.api.models_bulk import MemoryBulkGetInput
from server.memory.api.models_crud import MemoryGetByIdInput, MemoryGetInput
from server.memory.app import handlers, query
from server.memory.store import pg_memory
from server.observability import audit

MID = "6b47c9b7-0000-0000-0000-000000000001"
CANONICAL_ID = "6b47c9b7-0000-0000-0000-000000000002"
RECALLED = datetime(2026, 3, 1, 12, 0, 0)
HEAD = {
    "memory_id": MID,
    "org": "o",
    "namespace": "n",
    "agent": "a",
    "user_id": "-",
    "session_id": "-",
    "memory_key": "k",
    "memory_type": "semantic",
    "value": '"v"',
    "confidence": 1.0,
    "version": 7,
    "created_at": "2026-02-01 00:00:00",
    "status": "active",
    "pinned": False,
    "run_id": "-",
    "source_trace": "",
    "tags": [],
    "entities": [],
    # The counter row's values, as the head statement serves them.
    "evidence_count": 2,
    "recall_count": 5,
    "last_recalled_at": RECALLED,
}
# More usage than the counter row holds.
TOTALS = {
    "memory_id": MID,
    "evidence_count": 8,
    "recall_count": 9,
    "last_recalled_at": datetime(2026, 4, 1),
}


class _CH:
    """Answers the two phases of a read by id and a read of the stored row with HEAD, the
    usage totals with TOTALS and every other statement empty, and records what it was
    sent."""

    def __init__(self) -> None:
        self.sql: list[str] = []

    def totals_reads(self) -> list[str]:
        return [sql for sql in self.sql if "memory_usage_totals" in sql]

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.sql.append(sql)
        return [dict(TOTALS)] if "memory_usage_totals" in sql else []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        self.sql.append(sql)
        if "SELECT created_at, memory_key" in sql:
            return {"created_at": HEAD["created_at"], "memory_key": "k"}
        if "value AS value_text" in sql:
            return dict(HEAD)
        return None

    async def insert(self, *_: Any, **__: Any) -> None:
        return None


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> _CH:
    ch = _CH()

    async def head(*_: Any, **__: Any) -> dict[str, Any]:
        return dict(HEAD)

    async def heads(*_: Any, **__: Any) -> dict[str, Any]:
        return {"k": dict(HEAD)}

    async def holders(*_: Any, **__: Any) -> list[str]:
        return ["n"]

    async def reach(*_: Any, **__: Any) -> bool:
        return True

    async def nothing(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg_memory, "head_by_key", head)
    monkeypatch.setattr(pg_memory, "head_by_id", head)
    monkeypatch.setattr(pg_memory, "heads_for_identity", heads)
    monkeypatch.setattr(memory_repo, "namespaces_of_id", holders)
    monkeypatch.setattr(authz, "row_reach", reach)
    monkeypatch.setattr(audit, "emit", nothing)
    monkeypatch.setattr(query, "_record_read_exposure", lambda *_: None)
    monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
    return ch


def _get_input(**fields: Any) -> MemoryGetInput:
    return MemoryGetInput(org="o", namespace="n", agent="a", memory_key="k", **fields)


async def _get() -> Any:
    return await handlers.handle_memory_get(_get_input())


async def _bulk_get() -> Any:
    out = await query.handle_memory_bulk_get(
        MemoryBulkGetInput(org="o", namespace="n", agent="a", memory_keys=["k"])
    )
    return out.results["k"]


def _recall(out: Any) -> tuple[int, datetime]:
    return out.recall_count, out.last_recalled_at.replace(tzinfo=None)


@pytest.mark.asyncio
@pytest.mark.parametrize("read", [_get, _bulk_get])
async def test_a_postgres_head_read_serves_the_counter_row_without_the_usage_totals(
    ch: _CH, read: Any
) -> None:
    out = await read()
    assert _recall(out) == (5, RECALLED)
    assert not ch.totals_reads()


@pytest.mark.asyncio
async def test_a_clickhouse_get_raises_the_row_to_the_usage_totals(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    out = await _get()
    assert _recall(out) == (9, TOTALS["last_recalled_at"])
    assert len(ch.totals_reads()) == 1


@pytest.mark.asyncio
async def test_a_followed_duplicate_serves_the_canonical_counter_row(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def duplicate(*_: Any, **__: Any) -> dict[str, Any]:
        return {**HEAD, "status": "duplicate", "duplicate_of": CANONICAL_ID}

    async def canonical(*_: Any, **__: Any) -> dict[str, Any]:
        return {**HEAD, "memory_id": CANONICAL_ID, "memory_key": "c", "recall_count": 6}

    monkeypatch.setattr(pg_memory, "head_by_key", duplicate)
    monkeypatch.setattr(pg_memory, "head_by_id", canonical)
    out = await handlers.handle_memory_get(_get_input(follow=True))
    assert (out.memory_id, out.resolved_from) == (CANONICAL_ID, "k")
    assert _recall(out) == (6, RECALLED)
    assert not ch.totals_reads()


@pytest.mark.asyncio
@pytest.mark.parametrize("postgres", [True, False], ids=["postgres", "clickhouse"])
async def test_a_read_by_id_reads_no_usage_totals(
    ch: _CH, monkeypatch: pytest.MonkeyPatch, postgres: bool
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: postgres)
    out = await handlers.handle_memory_get_by_id(MemoryGetByIdInput(org="o", memory_id=MID))
    assert out.found and out.memory_key == "k"
    assert not ch.totals_reads()


@pytest.mark.asyncio
async def test_a_readable_version_reads_no_usage_totals_on_clickhouse(
    ch: _CH, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    found = await handlers.readable_version(_get_input())
    assert found is not None and found.version == 7
    assert not ch.totals_reads()
