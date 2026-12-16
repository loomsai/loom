"""The retention recalculation worker (`server/erasure/workers/retention_recalc.py`): when
a round starts, which recalculations count for it, and what the ledger says after it."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.erasure.domain.retention_restamp import Entry
from server.erasure.store import retention_recalc as store
from server.erasure.store.mutations import MutationFailed
from server.erasure.workers import retention_recalc as worker
from server.storage import retention_overrides

NOW = datetime(2026, 6, 1, 12, 0, 0)
TABLE = "loom.conversations"
PARTITIONS = ["202605", "202606"]


class _World:
    """The directory's lowerings, the ledger, and the mutations ClickHouse holds."""

    def __init__(self, *lowered: tuple[str, datetime]) -> None:
        self.lowered = dict(lowered)
        self.ledger: dict[str, Entry] = {}
        self.mutations: list[dict[str, Any]] = []
        self.clock = NOW
        self.planned: str | None = "ALTER TABLE loom.conversations MODIFY TTL ..."
        self.clause_on_table = True

    def entry(self, namespace: str) -> Entry:
        lowered = self.lowered[namespace]
        return self.ledger.get(namespace) or Entry("o", namespace, lowered, 7, lowered_at=lowered)

    def due(self) -> list[Entry]:
        rows = [replace(self.entry(ns), lowered_at=at) for ns, at in self.lowered.items()]
        return [e for e in rows if e.lowered_at > e.recalc_lowered_at]

    async def step(self) -> dict[str, int]:
        return await worker.recalculate_table(self, TABLE, self.due())

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def due(tables: list[str], *, ch: Any = None) -> dict[str, list[Entry]]:
            return {TABLE: self.due()} if TABLE in tables else {}

        async def record(table: str, rows: list[Entry], *, ch: Any = None) -> None:
            self.ledger.update({e.namespace: e for e in rows})

        async def partitions(table: str, rows: list[Entry], *, ch: Any = None) -> list[str]:
            return PARTITIONS

        async def server_now(*, ch: Any = None) -> datetime:
            return self.clock

        async def latest_mutation(table: str, tag: str, *, since: datetime, ch: Any) -> Any:
            found = [m for m in self.mutations if m["tag"] == tag and m["created"] >= since]
            return found[-1] if found else None

        async def planned_alters(settings_obj: Any, ch: Any) -> dict[str, str]:
            return {TABLE: self.planned} if self.planned else {}

        async def current_ttl_matches(ch: Any, table: str, alter_sql: str) -> bool:
            return self.clause_on_table

        async def current_ttl(ch: Any, table: str) -> str:
            return "ts + toIntervalDay(30)" if self.planned else ""

        monkeypatch.setattr(store, "due", due)
        monkeypatch.setattr(store, "record", record)
        monkeypatch.setattr(store, "partitions", partitions)
        monkeypatch.setattr(store, "server_now", server_now)
        monkeypatch.setattr(store, "latest_mutation", latest_mutation)
        monkeypatch.setattr(retention_overrides, "planned_alters", planned_alters)
        monkeypatch.setattr(retention_overrides, "current_ttl_matches", current_ttl_matches)
        monkeypatch.setattr(retention_overrides, "current_ttl", current_ttl)

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
        params = params or {}
        if sql.startswith("KILL MUTATION"):
            self.mutations = [m for m in self.mutations if m["mutation_id"] != params["id"]]
            return
        tag = store._materialize_tag(str(params["p"]))
        mutation_id = f"mutation_{len(self.mutations)}.txt"
        self.mutations.append(
            {"tag": tag, "created": self.clock, "is_done": 0, "mutation_id": mutation_id}
        )

    def finish_all(self) -> None:
        for m in self.mutations:
            m["is_done"] = 1


@pytest.mark.asyncio
async def test_no_round_starts_before_the_lowering_is_on_the_table(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(("a", NOW - timedelta(minutes=1)))
    world.install(monkeypatch)
    world.clause_on_table = False
    assert await world.step() == {"recalc_waiting": 1}
    assert not world.ledger and not world.mutations


@pytest.mark.asyncio
async def test_a_round_submits_each_partition_and_records_the_lowering_once_all_finish(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(("a", NOW - timedelta(minutes=1)))
    world.install(monkeypatch)
    assert await world.step() == {"recalc_running": 2}
    assert len(world.mutations) == 2 and world.ledger["a"].in_flight
    # still running: nothing is submitted twice and nothing is recorded
    world.clock += timedelta(minutes=5)
    assert await world.step() == {"recalc_running": 2}
    assert len(world.mutations) == 2 and world.ledger["a"].in_flight
    world.finish_all()
    assert await world.step() == {"recalculated": 1}
    a = world.ledger["a"]
    assert a.recalc_lowered_at == a.lowered_at and not a.in_flight
    assert await world.step() == {}


@pytest.mark.asyncio
async def test_a_recalculation_from_before_the_round_does_not_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = _World(("a", NOW - timedelta(minutes=1)))
    world.install(monkeypatch)
    for p in PARTITIONS:  # an operator's, or an earlier round's, under the old clause
        tag = store._materialize_tag(p)
        world.mutations.append(
            {"tag": tag, "created": NOW - timedelta(hours=1), "is_done": 1, "mutation_id": p}
        )
    assert await world.step() == {"recalc_running": 2}
    assert len(world.mutations) == 4


@pytest.mark.asyncio
async def test_a_namespace_lowered_again_during_a_round_stays_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first = NOW - timedelta(minutes=1)
    world = _World(("a", first))
    world.install(monkeypatch)
    await world.step()
    world.lowered["a"] = NOW + timedelta(minutes=1)
    world.clock += timedelta(minutes=5)
    world.finish_all()
    assert await world.step() == {"recalculated": 1}
    assert world.ledger["a"].recalc_lowered_at == first
    # the next round covers the second lowering, with recalculations created after it
    assert await world.step() == {"recalc_running": 2}
    assert len(world.mutations) == 4


@pytest.mark.asyncio
async def test_a_failing_recalculation_is_killed_and_submitted_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A failing mutation would hold back every later one on the table."""
    world = _World(("a", NOW - timedelta(minutes=1)))
    world.install(monkeypatch)
    await world.step()
    failing = world.mutations[0]
    failing["latest_fail_reason"] = "Code: 241. Memory limit exceeded"
    with pytest.raises(MutationFailed):
        await world.step()
    assert failing not in world.mutations and world.ledger["a"].in_flight
    assert await world.step() == {"recalc_running": 2}
    assert len(world.mutations) == 2


@pytest.mark.asyncio
async def test_a_table_left_without_a_ttl_needs_no_recalculation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MATERIALIZE TTL on a table with no TTL fails until one returns."""
    lowered = NOW - timedelta(minutes=1)
    world = _World(("a", lowered))
    world.install(monkeypatch)
    world.planned = None
    assert await world.step() == {"recalculated": 1}
    assert world.ledger["a"].recalc_lowered_at == lowered and not world.mutations
    # removed while a round ran: the round closes and submits nothing more
    world.lowered["a"] = NOW
    world.planned = "ALTER TABLE loom.conversations MODIFY TTL ..."
    await world.step()
    submitted = len(world.mutations)
    world.planned = None
    assert await world.step() == {"recalculated": 1}
    assert world.ledger["a"].recalc_lowered_at == NOW and len(world.mutations) == submitted


@pytest.mark.asyncio
async def test_a_ledger_row_carries_every_column_of_the_ledger() -> None:
    from tests.unit.ch_fake import RecordingCH
    from tests.unit.schema_ddl import columns

    ch = RecordingCH()
    await store.record(TABLE, [Entry("o", "a", NOW, 7, lowered_at=NOW)], ch=ch)
    (row,) = ch.inserted(store.LEDGER)
    assert set(row) == set(columns("retention_restamps"))


@pytest.mark.asyncio
async def test_a_table_that_fails_does_not_stop_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    tables = [t.table for t in retention_overrides.TARGETS]
    reached: list[str] = []

    async def due(names: list[str], *, ch: Any = None) -> dict[str, list[Entry]]:
        return {name: [Entry("o", "a", NOW, 7, lowered_at=NOW)] for name in names}

    async def recalculate_table(ch: Any, table: str, rows: list[Entry], **_: Any) -> dict[str, int]:
        reached.append(table)
        if table == tables[0]:
            raise RuntimeError("Code: 241. Memory limit exceeded")
        return {"recalc_running": 1}

    async def no_states(ch: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(worker, "get_client", lambda: None)
    monkeypatch.setattr(worker.retention_state, "table_states", no_states)
    monkeypatch.setattr(store, "due", due)
    monkeypatch.setattr(worker, "recalculate_table", recalculate_table)
    with pytest.raises(RuntimeError, match="Memory limit"):
        await worker.run_pass()
    assert len(tables) > 1 and reached == tables


@pytest.mark.asyncio
async def test_the_lowerings_and_the_planned_clause_are_read_alike() -> None:
    """A clause planned from a staler read than the lowerings' could miss one of them."""
    from tests.unit.ch_fake import RecordingCH

    ch = RecordingCH(strict=False)
    await store.due([TABLE], ch=ch)
    await retention_overrides.planned_alters(retention_overrides.settings, ch)
    lowerings, overrides = (c.sql for c in ch.calls)
    assert "loom.namespaces FINAL" in lowerings and "loom.namespaces FINAL" in overrides
    assert "select_sequential_consistency = 1" in lowerings
    assert "select_sequential_consistency = 1" in overrides
