"""`knowledge.source.list` answers each namespace source's held values in `held_now`, from
one grouped count for the list, capped one past a held list's page; a mirrored source gets
null, since its held list leaves out what a reader may not read, and a failed count leaves
every one null without failing the list."""

from __future__ import annotations

from typing import Any

import pytest

from server.knowledge.app import sources
from server.knowledge.store import held_items
from server.observability import degradations
from tests.unit.held_items_world import mirrored, source


class Client:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.statements: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> list[dict[str, Any]]:
        self.statements.append((sql, params))
        return self.rows


async def test_one_grouped_statement_counts_every_source_capped() -> None:
    client = Client([{"source_name": "wiki", "n": 201}])
    names = [f"s{n}" for n in range(300)] + ["wiki"]
    counts = await held_items.held_counts("acme", "docs", names, cap=201, ch=client)  # type: ignore[arg-type]
    assert counts == {"wiki": 201}
    ((sql, params),) = client.statements
    assert "GROUP BY source_name" in sql and "least(count(), {cap:UInt32})" in sql
    assert "state = 'held'" in sql and params["cap"] == 201


async def test_the_list_fills_held_now_and_leaves_a_mirrored_source_null(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked: list[list[str]] = []

    async def counts(org: str, ns: str, names: list[str], *, cap: int, **_: Any) -> dict[str, int]:
        asked.append(sorted(names))
        assert cap == 201
        return {"wiki": 3}

    monkeypatch.setattr(sources.held_store, "held_counts", counts)
    found = [source(), source(name="handbook"), mirrored()]
    entries = [_Entry() for _ in found]
    await sources._count_held("acme", "docs", found, entries)  # type: ignore[arg-type]
    assert [e.sync.held_now for e in entries] == [3, 0, None]
    assert asked == [["handbook", "wiki"]]


async def test_a_list_of_mirrored_sources_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    async def counts(*_: Any, **__: Any) -> dict[str, int]:
        raise AssertionError("no count for a mirrored source")

    monkeypatch.setattr(sources.held_store, "held_counts", counts)
    entries = [_Entry()]
    await sources._count_held("acme", "docs", [mirrored()], entries)  # type: ignore[arg-type]
    assert entries[0].sync.held_now is None


async def test_a_failed_count_leaves_held_now_null_and_is_noted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def counts(*_: Any, **__: Any) -> dict[str, int]:
        raise ConnectionError("store down")

    monkeypatch.setattr(sources.held_store, "held_counts", counts)
    entries = [_Entry(), _Entry()]
    degradations.begin()
    await sources._count_held("acme", "docs", [source(), mirrored()], entries)  # type: ignore[arg-type]
    assert [e.sync.held_now for e in entries] == [None, None]
    assert any("held_counts_unread" in n for n in degradations.current())


class _Sync:
    held_now: int | None = None


class _Entry:
    def __init__(self) -> None:
        self.sync = _Sync()
