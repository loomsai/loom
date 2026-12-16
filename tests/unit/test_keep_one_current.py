"""One value of a single-valued relation stays current only while a live row holds it,
and which writes to `loom.memory` settle the relations their rows link."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.memory.app import graph_holders, graph_settle, graph_undo, triple_projections

LONDON = ("user", "live_in", "london")
PARIS = ("user", "live_in", "paris")
SCOPE = SimpleNamespace(org="o", namespace="ns", agent="a")


def _row(fact: tuple[str, str, str], *, closed: datetime | None, seen: datetime) -> dict[str, Any]:
    return {
        "subject": fact[0],
        "relation": fact[1],
        "object": fact[2],
        "valid_from": None,
        "valid_to": closed,
        "invalid_at": closed,
        "seen_at": seen,
    }


def _relation() -> list[dict[str, Any]]:
    """London, closed an hour ago when Paris was stated; Paris open since."""
    closed = naive_utc_now().replace(microsecond=0) - timedelta(hours=1)
    return [
        _row(LONDON, closed=closed, seen=closed - timedelta(days=1)),
        _row(PARIS, closed=None, seen=closed + timedelta(microseconds=7)),
    ]


@pytest.fixture
def restated(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """What a fallback asked the Undo to state again."""
    calls: list[dict[str, Any]] = []

    async def reopen(input: Any, ids: list[str], **kw: Any) -> None:
        calls.append({"ids": ids, **kw})

    monkeypatch.setattr(graph_undo, "reopen_held_facts", reopen)
    return calls


def _held(monkeypatch: pytest.MonkeyPatch, *facts: tuple[str, str, str]) -> list[list[Any]]:
    """Live rows hold `facts` and no other value; returns what was asked."""
    asked: list[list[Any]] = []

    async def holders(org: str, namespace: str, triples: list[Any], *, ch: Any, rows: Any = None):
        asked.append(list(triples))
        at = naive_utc_now()
        held = {t: {graph_holders.Holder("m1", "sha", at)} for t in triples if t in facts}
        return graph_holders.LiveHolders(held, [])

    monkeypatch.setattr(graph_holders, "live_holders", holders)
    return asked


async def test_a_value_without_support_is_not_current(monkeypatch, restated) -> None:
    # Fails when an open value counts as current though no live row holds it: Paris's
    # row is deleted, so London, which a live row still holds, is stated again, and
    # Paris is left out of the repair that would close London as it starts.
    _held(monkeypatch, LONDON)
    await triple_projections._keep_one_current(SCOPE, _relation(), ch=None)
    (call,) = restated
    assert call["facts"] == frozenset({LONDON})
    assert call["adapter_name"] == "row-fallback"
    assert call["unheld"] == frozenset({PARIS})


async def test_an_open_value_a_live_row_holds_is_current(monkeypatch, restated) -> None:
    # Fails when a relation whose current value has a live row is stated again.
    asked = _held(monkeypatch, LONDON, PARIS)
    await triple_projections._keep_one_current(SCOPE, _relation(), ch=None)
    assert restated == []
    assert asked == [[PARIS]]  # only the value that can be current is asked about


async def test_a_revision_that_moves_its_rows_own_value_reads_no_holder_again(
    monkeypatch, restated
) -> None:
    # Fails when the close of a revision asks again which live rows hold a value its
    # caller already found held: a row that moves from London to Paris has Paris as the
    # relation's only open value, and the close read that the row holds it.
    asked = _held(monkeypatch, PARIS)
    sent: list[dict[str, Any]] = []

    class Graph:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[Any]:
            sent.append(params)
            return _relation()

    async def no_cardinality(org: str, namespace: str) -> dict[str, str]:
        return {}

    async def no_edges(*args: Any, **kw: Any) -> None:
        return None

    from server.identity.app import namespace_ontology

    monkeypatch.setattr(namespace_ontology, "load_relation_cardinality", no_cardinality)
    monkeypatch.setattr(triple_projections, "_close_dropped_edges", no_edges)
    await triple_projections.after_the_close(SCOPE, [LONDON], frozenset({PARIS}), ch=Graph())
    assert [p["single"] for p in sent] == [[LONDON[:2]]]
    assert asked == [] and restated == []


async def test_a_value_the_close_did_not_find_held_is_still_asked_about(
    monkeypatch, restated
) -> None:
    # Fails when the close takes an open value for current because it was not asked
    # about: Paris is open and outside what the caller found held, and no row holds it,
    # so London, which a live row still holds, is stated again.
    asked = _held(monkeypatch, LONDON)
    await triple_projections._keep_one_current(
        SCOPE, _relation(), ch=None, held=frozenset({("user", "work_at", "acme")})
    )
    assert asked[0] == [PARIS]
    (call,) = restated
    assert call["facts"] == frozenset({LONDON}) and call["unheld"] == frozenset({PARIS})


async def test_no_value_is_stated_again_when_no_live_row_holds_one(monkeypatch, restated) -> None:
    # Fails when a relation left empty gets back a value whose row is gone too.
    _held(monkeypatch)
    await triple_projections._keep_one_current(SCOPE, _relation(), ch=None)
    assert restated == []


async def test_the_interval_repair_reads_no_unheld_value(monkeypatch) -> None:
    # Fails when the repair of a restated value weighs a value no live row holds, or
    # when a write's own repair, which names none, sends another statement text.
    from server.identity.app import namespace_ontology
    from server.memory.app import projections

    sent: list[tuple[str, dict[str, Any]]] = []

    class Graph:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[Any]:
            sent.append((sql, params))
            return []

    async def no_cardinality(org: str, namespace: str) -> dict[str, str]:
        return {}

    monkeypatch.setattr(namespace_ontology, "load_relation_cardinality", no_cardinality)
    new = [{"subject": "user", "relation": "live_in", "object": "london", "valid_from": None}]
    at = datetime(2026, 9, 1, 12)
    await projections.repair_intervals(SCOPE, new, ch=Graph(), at=at)
    await projections.repair_intervals(SCOPE, new, ch=Graph(), at=at, unheld=frozenset({PARIS}))
    (plain, plain_params), (held_only, params) = sent
    assert "NOT IN" not in plain and "unheld" not in plain_params
    assert "(subject, relation, object)\n              NOT IN {unheld:" in held_only
    assert params["unheld"] == [PARIS]
    assert held_only.replace(projections._HELD_ONLY, "") == plain


def _memory_row(memory_id: str, **over: Any) -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": "ns",
        "memory_id": memory_id,
        "status": "active",
        "tombstoned_at": None,
        "expires_at": None,
        "valid_to": None,
        "sensitivity": "",
        **over,
    }


@pytest.fixture
def scheduled(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The settles scheduled: `tasks` to run, and `runs`, each (the rows' ids, whether
    the interval repair runs)."""
    from server.memory.app import after_write

    runs: list[tuple[list[str], bool]] = []

    async def settle(org: str, namespace: str, ids: list[str], *, repair: bool) -> None:
        runs.append((ids, repair))

    def schedule(coro: Any, **_kw: Any) -> Any:
        tasks.append(coro)
        return SimpleNamespace(done=lambda: False, get_loop=asyncio.get_running_loop)

    tasks: list[Any] = []
    monkeypatch.setattr(graph_settle, "_settle", settle)
    monkeypatch.setattr(after_write, "schedule", schedule)
    monkeypatch.setattr(graph_settle, "_owed", {})
    monkeypatch.setattr(graph_settle, "_settling", {})
    return SimpleNamespace(runs=runs, tasks=tasks)


async def _run(scheduled: SimpleNamespace) -> None:
    for task in scheduled.tasks:
        await task


async def test_an_insert_settles_only_the_rows_it_retired(scheduled) -> None:
    # Fails when a retirement that closes none of its row's facts schedules no settle,
    # or when a live or superseded row (the follow settles it) schedules one.
    rows = [
        _memory_row("deleted", tombstoned_at=naive_utc_now()),
        _memory_row("rejected", status="rejected"),
        _memory_row("high", sensitivity="high"),
        _memory_row("live"),
        _memory_row("superseded", status="superseded"),
    ]
    graph_settle.observe_insert("loom.memory_versions", rows)
    graph_settle.observe_insert("loom.memory", rows)
    await _run(scheduled)
    assert scheduled.runs == [(["deleted", "high", "rejected"], False)]


async def test_a_burst_of_retirements_of_one_namespace_is_settled_by_one_task(scheduled) -> None:
    # Fails when every insert of a burst starts a settle of its own: the rows retired
    # while one is scheduled are taken by it.
    for memory_id in ("a", "b", "c"):
        graph_settle.observe_insert(
            "loom.memory", [_memory_row(memory_id, tombstoned_at=naive_utc_now())]
        )
    assert len(scheduled.tasks) == 1
    await _run(scheduled)
    assert scheduled.runs == [(["a", "b", "c"], False)]
    assert graph_settle._settling == {} and graph_settle._owed == {}


async def test_a_row_that_holds_again_is_settled_through_the_interval_repair(scheduled) -> None:
    # Fails when a write that makes a row a holder again leaves the value stated again
    # while it held none beside the row's own, or when a revised value, which its own
    # write reconciles, is settled a second time.
    from server.memory.app import graph_write_marks

    expired = SimpleNamespace(
        content_sha256="same",
        status="active",
        tombstoned_at=None,
        expires_at=naive_utc_now() - timedelta(hours=1),
        valid_to=None,
        sensitivity="",
    )
    high = SimpleNamespace(**{**vars(expired), "expires_at": None, "sensitivity": "high"})
    live = SimpleNamespace(**{**vars(expired), "expires_at": None})
    graph_write_marks.note_revision(expired, _memory_row("revived"), "same")
    graph_write_marks.note_revision(high, _memory_row("lowered"), "same")
    graph_write_marks.note_revision(live, _memory_row("touched"), "same")
    graph_write_marks.note_revision(expired, _memory_row("revised"), "other")
    graph_write_marks.note_rows(
        [_memory_row("restored"), _memory_row("gone", tombstoned_at=naive_utc_now())]
    )
    await _run(scheduled)
    assert scheduled.runs == [(["revived"], True), (["lowered"], True), (["restored"], True)]


async def test_a_write_noted_at_its_commit_settles_once_its_rows_have_landed(
    scheduled, monkeypatch
) -> None:
    # Fails when the half of a note that a caller runs at the commit schedules the
    # settle, or the half it runs once the rows are in ClickHouse records the write
    # again: under the Postgres authority a row is committed before it is published,
    # and a settle scheduled then reads the row it replaces.
    from server.memory.app import graph_write_marks

    expired = SimpleNamespace(
        content_sha256="same",
        status="active",
        tombstoned_at=None,
        expires_at=naive_utc_now() - timedelta(hours=1),
        valid_to=None,
        sensitivity="",
    )
    marked: list[tuple[str, str]] = []
    monkeypatch.setattr(graph_write_marks, "note_write", lambda org, ns: marked.append((org, ns)))
    graph_write_marks.mark_revision(expired, _memory_row("revived"), "same")
    graph_write_marks.mark_rows([_memory_row("demoted")])
    assert marked == [("o", "ns"), ("o", "ns")] and scheduled.tasks == []

    graph_write_marks.settle_revision(expired, _memory_row("revived"), "same")
    graph_write_marks.settle_rows([_memory_row("demoted")])
    await _run(scheduled)
    assert scheduled.runs == [(["revived"], True), (["demoted"], True)]
    assert len(marked) == 2


async def test_a_row_with_no_link_costs_one_read(monkeypatch) -> None:
    # Fails when the settle of a row that links no fact reads the relations or the
    # holders: a retirement of such a row costs one read of an empty key range.
    from server.memory.store import graph_settle as settle_store

    reads: list[str] = []

    async def linked(org: str, namespace: str, ids: Any, *, ch: Any) -> list[Any]:
        reads.append("links")
        return []

    async def relation_rows(*args: Any, **kw: Any) -> list[Any]:
        reads.append("relations")
        return []

    monkeypatch.setattr(settle_store, "linked_facts", linked)
    monkeypatch.setattr(settle_store, "relation_rows", relation_rows)
    await triple_projections.settle_single_valued(SCOPE, ["m1"], repair=False, ch=None)
    assert reads == ["links"]


async def test_the_settle_reads_bind_their_lists_a_slice_at_a_time() -> None:
    # Fails when a settle of a burst of retirements binds every row id, or every
    # relation, as one parameter: ClickHouse refuses a parameter past its field limit,
    # and the relations of the whole burst would stay empty. A fact rows of two slices
    # link is returned once.
    import uuid

    from server.core.ch_params import FIELD_BYTES, fits
    from server.memory.store import graph_settle as settle_store

    sent: list[dict[str, Any]] = []

    class Graph:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[Any]:
            sent.append(params)
            if "ids" in params:
                return [dict(zip(("subject", "relation", "object"), LONDON, strict=True))]
            return [{"relation": relation} for _subject, relation in params["relations"]]

    ids = [str(uuid.UUID(int=n)) for n in range(2 * FIELD_BYTES // 38)]
    assert not fits(ids)
    assert await settle_store.linked_facts("o", "ns", ids, ch=Graph()) == [LONDON]
    assert len(sent) > 1 and all(fits(p["ids"]) for p in sent)
    assert [i for p in sent for i in p["ids"]] == ids

    sent.clear()
    relations = [("user", f"relation_{n:05d}") for n in range(2 * FIELD_BYTES // 28)]
    assert not fits(relations)
    rows = await settle_store.relation_rows("o", "ns", relations, ch=Graph())
    assert len(sent) > 1 and all(fits(p["relations"]) for p in sent)
    assert [r["relation"] for r in rows] == [relation for _subject, relation in relations]


def test_the_settle_is_registered_on_the_clickhouse_client() -> None:
    # Fails when no process schedules the settle: the composition root registers the
    # observer once, beside the graph write marks.
    from server.core import ch as chmod
    from server.wiring import wire

    wire()
    assert chmod._INSERT_OBSERVERS.count(graph_settle.observe_insert) == 1
