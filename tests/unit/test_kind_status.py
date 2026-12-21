"""`kind_status.recompute` over stubbed reads and a stubbed version write that re-reads its
heads and runs `skip` and `update` on them: a row already holding its status is not
written; a pass that read older evidence never overwrites a newer status; a pass that wrote
is checked by the next, and one whose rows are gone by its write ends the call; the answer
names each status the call wrote; a status that keeps moving answers 503; an experiment a
reader of the hypothesis cannot read assesses nothing; the reads take the whole namespace,
the calling writer's row first; and the records read hold the newest of every hypothesis
row's writer, however many write a key. A planned experiment assesses nothing, and
`after_experiments` recomputes what the live evidence edges out of its experiments reach,
a slice of keys at a time, only while the kinds gate is open."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.app import kind_status
from server.memory.domain.record_kinds import KindHead
from server.memory.domain.upstream import Edge
from server.memory.store import KindRecord, operator_edges, pg_memory
from server.memory.store.lifecycle import CONTENDED_TRIES
from server.memory.store.records import active_kind_records
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl
from tests.unit.kinds_rows import head

HYP = "hyp:ledger-latency"
T0 = datetime(2026, 12, 14, 9, 30, tzinfo=UTC)
REFUTED = ("kind-status:refuted", "kind-status-by:exp:a", "kind-status-on:2026-12-14")
SUPPORTED = ("kind-status:supported", "kind-status-by:exp:b", "kind-status-on:2026-12-15")


def _edge(exp: str, relation: str, at: datetime = T0) -> Edge:
    return Edge(exp, HYP, relation, at.replace(microsecond=0), "agent:a", "-", False, at)


def _exp(key: str, **identity: Any) -> KindHead:
    return head("experiment", (), memory_key=key, memory_id=f"id-{key}", **identity)


class _World:
    def __init__(self) -> None:
        self.edges: list[Edge] = []
        self.heads: dict[str, KindHead] = {"h1": head("hypothesis", ("perf",), memory_id="h1")}
        self.records: list[KindRecord] = []
        # The writers each pass read the records of.
        self.writers: list[list[tuple[str, str, str, str]]] = []
        self.passes = 0
        self.scopes: list[Any] = []
        self.firsts: list[Any] = []  # the identity each heads read keeps first at its key
        self.writes: list[dict[str, tuple[str, ...]]] = []
        # Run at each pass's read (with its number) and before each write: another writer.
        self.at_read: Callable[[int], None] = lambda _n: None
        self.at_write: Callable[[], None] = lambda: None
        self.contended = 0

    def hypothesis(self) -> KindHead:
        return self.heads["h1"]

    def put(self, tags: tuple[str, ...]) -> None:
        """Another writer's version of the hypothesis row holding `tags`."""
        h = self.hypothesis()
        self.heads["h1"] = dataclasses.replace(h, tags=tags, version=h.version + 1)


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    async def evidence_into(org: str, ns: str, keys: list[str], **_k: Any) -> list[Edge]:
        w.passes += 1
        w.at_read(w.passes)
        return [e for e in w.edges if e.to_key in keys]

    async def kind_heads(
        org: str, ns: str, keys: list[str], *, scope: Any, first: Any
    ) -> list[KindHead]:
        w.scopes.append(scope)
        w.firsts.append(first)
        return [h for h in w.heads.values() if h.memory_key in keys]

    async def active_kind_records(
        org: str, ns: str, schema: str, writers: list[tuple[str, str, str, str]]
    ) -> Any:
        assert schema == "hypothesis"
        w.writers.append(list(writers))
        return [r for r in w.records if (r.memory_key, *r.identity) in writers]

    async def write_versions_by_ids(
        org: str, ids: list[str], update: Any, *, skip: Any, **kw: Any
    ) -> int:
        assert kw["exact"] and kw["strong"] and kw["carry"] == ("tags", "memory_type")
        w.at_write()
        if w.contended:
            w.contended -= 1
            raise pg_memory.AdmissionContendedError("moved")
        rows = []
        # A row gone by the re-read is left out, as the store's write leaves it.
        for mid, h in ((mid, w.heads[mid]) for mid in ids if mid in w.heads):
            row = SimpleNamespace(**dataclasses.asdict(h))
            row.tags = list(h.tags)
            if not skip(row):
                rows.append((mid, h, update(row)))
        for mid, h, overrides in rows:
            w.heads[mid] = dataclasses.replace(
                h, tags=tuple(overrides["tags"]), version=h.version + 1
            )
        if rows:
            w.writes.append({mid: tuple(o["tags"]) for mid, _h, o in rows})
        return len(rows)

    monkeypatch.setattr(operator_edges, "evidence_into", evidence_into)
    monkeypatch.setattr(kind_status, "kind_heads", kind_heads)
    monkeypatch.setattr(kind_status, "active_kind_records", active_kind_records)
    monkeypatch.setattr(kind_status, "write_versions_by_ids", write_versions_by_ids)
    return w


def _recompute(keys: list[str] | None = None) -> Any:
    return asyncio.run(kind_status.recompute("o", "n", keys or [HYP], actor="user:maya"))


def test_recompute_skips_rows_whose_tags_match(world: _World) -> None:
    world.heads["exp:a"] = _exp("exp:a")
    world.edges = [_edge("exp:a", "refutes")]
    # The status already held, in another tag order.
    world.put((*REFUTED[::-1], "perf"))
    assert _recompute() == []
    assert world.passes == 1 and world.writes == []


def test_recompute_writes_the_latest_assessment_and_answers_it(world: _World) -> None:
    world.heads["exp:a"] = _exp("exp:a")
    world.edges = [_edge("exp:a", "refutes")]
    out = _recompute()
    assert world.hypothesis().tags == ("perf", *REFUTED)
    assert [(s.memory_id, s.status, s.status_by, s.status_on) for s in out] == [
        ("h1", "refuted", "exp:a", "2026-12-14")
    ]
    # The written pass is checked by a second that writes nothing.
    assert world.passes == 2 and len(world.writes) == 1


def test_a_writers_stated_status_is_an_assessment(world: _World) -> None:
    stated = T0 + timedelta(days=2)
    fields = json.dumps({"stated_status": "supported", "stated_at": stated.isoformat()})
    written = stated.replace(tzinfo=None) + timedelta(seconds=1)
    world.records = [KindRecord(HYP, ("a", "-", "-"), "rec-1", fields, written)]
    world.heads["exp:a"] = _exp("exp:a")
    world.edges = [_edge("exp:a", "refutes")]
    out = _recompute()
    assert [(s.status, s.status_by, s.status_on) for s in out] == [
        ("supported", "writer", "2026-12-16")
    ]
    # Another writer's record states nothing for this row.
    world.records = [KindRecord(HYP, ("b", "-", "-"), "rec-2", fields, written)]
    assert _recompute()[0].status_by == "exp:a"


def test_recompute_reads_the_record_of_every_hypothesis_row_it_read(world: _World) -> None:
    # Sixty writers at one key: the one that stated a status sorts last and keeps it.
    agents = [f"agent-{i:02d}" for i in range(60)]
    world.heads = {a: head("hypothesis", (), memory_id=a, agent=a) for a in agents}
    world.heads["fact"] = head("semantic", (), memory_id="fact", agent="agent-zz")
    fields = json.dumps({"stated_status": "refuted", "stated_at": T0.isoformat()})
    world.records = [KindRecord(HYP, (agents[-1], "-", "-"), "rec-1", fields, T0)]
    out = _recompute()
    assert [(s.agent, s.status, s.status_by) for s in out] == [(agents[-1], "refuted", "writer")]
    # The fact's row at the key is no hypothesis: no record of its writer is read.
    assert world.writers[0] == [(HYP, a, "-", "-") for a in agents]


def test_active_kind_records_reads_the_newest_record_of_each_named_writer(
    tmp_path: Path,
) -> None:
    if CLICKHOUSE is None:
        pytest.skip("clickhouse binary not installed")
    ch = KeptCH(tmp_path, ddl("memory_records"))

    def record(n: int, agent: str, status: str, key: str = HYP) -> dict[str, Any]:
        return {
            "record_id": f"00000000-0000-0000-0000-{n:012d}",
            "org": "o",
            "namespace": "n",
            "schema_id": "00000000-0000-0000-0000-0000000000a1",
            "schema_name": "hypothesis",
            "memory_key": key,
            "identity_agent": agent,
            "record_json": json.dumps({"stated_status": status}),
            "version": 100 + n,
            "created_at": "2026-12-14 09:30:00",
        }

    agents = [f"agent-{i:02d}" for i in range(60)]
    rows = [record(i, a, "open") for i, a in enumerate(agents)]
    # The last writer's two racing records, the newer read; a writer not named; a named
    # writer's record at another key.
    rows += [record(60, agents[-1], "refuted"), record(61, "agent-60", "supported")]
    rows += [record(62, agents[0], "supported", key="hyp:other")]
    cols = ", ".join(rows[0])
    data = "\n".join(json.dumps(r) for r in rows)
    asyncio.run(
        ch.execute(
            f"INSERT INTO loom.memory_records ({cols}) "
            f"SELECT {cols} FROM format(JSONEachRow, $${data}$$)"
        )
    )
    writers = [(HYP, a, "-", "-") for a in agents]
    got = asyncio.run(active_kind_records("o", "n", "hypothesis", writers, ch=ch))
    assert sorted((r.memory_key, *r.identity) for r in got) == writers
    stated = {r.identity[0]: json.loads(r.record_json)["stated_status"] for r in got}
    assert stated[agents[-1]] == "refuted" and stated[agents[0]] == "open"
    assert asyncio.run(active_kind_records("o", "n", "hypothesis", [], ch=ch)) == []


def test_a_stated_time_reads_no_later_than_the_second_its_record_was_written(
    world: _World,
) -> None:
    # A stored stated_at past the record's own write (an older build's memory.record.write
    # took one) reads as the end of that second, so a later experiment still outranks it.
    fields = '{"stated_status": "supported", "stated_at": "2099-01-01T00:00:00+00:00"}'
    world.records = [KindRecord(HYP, ("a", "-", "-"), "rec-1", fields, T0.replace(tzinfo=None))]
    out = _recompute()
    assert [(s.status, s.status_by, s.status_on) for s in out] == [
        ("supported", "writer", "2026-12-14")
    ]
    world.heads["exp:a"] = _exp("exp:a")
    world.edges = [_edge("exp:a", "refutes", T0 + timedelta(seconds=1))]
    assert [(s.status, s.status_by) for s in _recompute()] == [("refuted", "exp:a")]


def test_a_recompute_that_read_older_evidence_does_not_overwrite_a_newer_status(
    world: _World,
) -> None:
    world.heads |= {"exp:a": _exp("exp:a"), "exp:b": _exp("exp:b")}
    world.edges = [_edge("exp:a", "refutes")]

    def newer() -> None:
        # Before this pass writes, exp:b's link lands and its own recompute writes v2.
        if world.hypothesis().version == 1:
            world.edges.append(_edge("exp:b", "supports", T0 + timedelta(days=1)))
            world.put(("perf", *SUPPORTED))

    world.at_write = newer
    assert _recompute() == []
    assert world.writes == [] and world.passes == 2
    assert world.hypothesis().tags == ("perf", *SUPPORTED)


def test_a_pass_that_wrote_is_verified_by_reading_again(world: _World) -> None:
    world.heads["exp:a"] = _exp("exp:a")
    world.edges = [_edge("exp:a", "refutes")]

    def removed(n: int) -> None:
        # The refuting edge is removed after the first pass read it.
        if n == 2:
            world.edges.clear()

    world.at_read = removed
    out = _recompute()
    assert world.passes == 3
    assert world.writes == [{"h1": ("perf", *REFUTED)}, {"h1": ("perf",)}]
    assert [(s.memory_id, s.status, s.status_by) for s in out] == [("h1", "open", "")]


def test_a_pass_whose_rows_are_gone_by_its_write_ends_the_call(world: _World) -> None:
    world.heads["exp:a"] = _exp("exp:a")
    world.edges = [_edge("exp:a", "refutes")]

    def deleted() -> None:
        # The hypothesis row is deleted between the pass's read and its write.
        world.heads.pop("h1", None)

    world.at_write = deleted
    assert _recompute() == []
    assert world.passes == 1 and world.writes == []


def test_the_answer_names_the_status_this_call_wrote(world: _World) -> None:
    world.heads |= {"exp:a": _exp("exp:a"), "exp:b": _exp("exp:b")}
    world.edges = [_edge("exp:a", "refutes")]

    def newer(n: int) -> None:
        # After this call writes refuted, exp:b's link lands and its own recompute writes
        # supported, which the checking pass reads and leaves.
        if n == 2:
            world.edges.append(_edge("exp:b", "supports", T0 + timedelta(days=1)))
            world.put(("perf", *SUPPORTED))

    world.at_read = newer
    out = _recompute()
    assert [(s.status, s.status_by) for s in out] == [("refuted", "exp:a")]
    assert world.passes == 2 and world.hypothesis().tags == ("perf", *SUPPORTED)


def test_three_passes_that_all_write_answer_503(world: _World) -> None:
    world.heads |= {"exp:a": _exp("exp:a"), "exp:b": _exp("exp:b")}
    refutes, supports = _edge("exp:a", "refutes"), _edge("exp:b", "supports", T0 + timedelta(1))

    def flip(n: int) -> None:
        world.edges = [refutes] if n % 2 else [refutes, supports]

    world.at_read = flip
    with pytest.raises(pg_memory.AdmissionContendedError) as e:
        _recompute()
    assert e.value.status_code == 503 and len(world.writes) == CONTENDED_TRIES


def test_recompute_retries_a_contended_write_then_answers_503(world: _World) -> None:
    world.heads["exp:a"] = _exp("exp:a")
    world.edges = [_edge("exp:a", "refutes")]
    world.contended = 1
    assert [s.status for s in _recompute()] == ["refuted"]
    world.put(("perf",))
    world.contended = CONTENDED_TRIES
    with pytest.raises(pg_memory.AdmissionContendedError):
        _recompute()
    assert world.hypothesis().tags == ("perf",)


def test_an_experiment_a_reader_cannot_reach_sets_nothing(world: _World) -> None:
    world.heads["h1"] = head("hypothesis", ("perf",), memory_id="h1", user_id="u1")
    # A later refutation by another user's experiment, which a reader of the row may not
    # read, assesses nothing; the same user's experiment does.
    world.heads |= {"exp:a": _exp("exp:a", user_id="u2"), "exp:b": _exp("exp:b", user_id="u1")}
    world.edges = [_edge("exp:a", "refutes", T0 + timedelta(days=1)), _edge("exp:b", "supports")]
    out = _recompute()
    assert [(s.status, s.status_by) for s in out] == [("supported", "exp:b")]


def test_tests_assesses_nothing_and_a_missing_experiment_row_counts_for_nothing(
    world: _World,
) -> None:
    world.heads["exp:a"] = _exp("exp:a")
    world.edges = [_edge("exp:a", "tests"), _edge("exp:gone", "refutes")]
    assert _recompute() == [] and world.writes == []


def test_recompute_reads_the_whole_namespace(world: _World) -> None:
    _recompute()
    assert world.scopes == [WHOLE_NAMESPACE]


def test_recompute_reads_the_writers_row_first(world: _World) -> None:
    # A key past its bound of rows still sets the row of the writer that recorded it.
    mine = ("a", "u9", "s9")
    asyncio.run(kind_status.recompute("o", "n", [HYP], actor="user:maya", writer=mine))
    _recompute()
    assert world.firsts == [mine, None]


def test_recompute_refuses_more_than_edge_keys(world: _World) -> None:
    keys = [f"hyp:{i}" for i in range(operator_edges.EDGE_KEYS + 1)]
    with pytest.raises(ValueError):
        _recompute(keys)
    assert world.passes == 0


def test_a_planned_experiments_outcome_edge_assesses_nothing(world: _World) -> None:
    world.heads["exp:a"] = head("experiment", ("kind-status:planned",), memory_key="exp:a")
    world.edges = [_edge("exp:a", "refutes")]
    assert _recompute() == []
    assert world.hypothesis().tags == ("perf",)
    # An experiment row with no status tag reads done.
    world.heads["exp:a"] = _exp("exp:a")
    assert [(s.status, s.status_by) for s in _recompute()] == [("refuted", "exp:a")]


def test_a_key_with_a_planned_and_a_done_row_counts_through_the_done_row(world: _World) -> None:
    world.heads["exp:a"] = head(
        "experiment", ("kind-status:planned",), memory_key="exp:a", memory_id="p", agent="b"
    )
    world.heads["exp:a-done"] = head(
        "experiment", ("kind-status:done",), memory_key="exp:a", memory_id="d"
    )
    world.edges = [_edge("exp:a", "refutes")]
    assert [(s.status, s.status_by) for s in _recompute()] == [("refuted", "exp:a")]


class _After:
    def __init__(self) -> None:
        self.open = True
        self.edge_reads: list[list[str]] = []
        self.recomputed: list[list[str]] = []


@pytest.fixture
def after(monkeypatch: pytest.MonkeyPatch) -> _After:
    from server.memory.app import kind_records

    w = _After()
    edges = [
        {"to_key": f"hyp:{i:03d}", "relation": "refutes", "tombstoned_at": None} for i in range(250)
    ]
    edges.append({"to_key": "hyp:removed", "relation": "supports", "tombstoned_at": T0})

    async def kinds_open() -> bool:
        return w.open

    async def edge_rows_out(
        org: str, ns: str, keys: list[str], *, relations: Any, ch: Any = None
    ) -> list[dict[str, Any]]:
        assert relations == kind_status.EVIDENCE_RELATIONS
        w.edge_reads.append(list(keys))
        return edges

    async def recompute(org: str, ns: str, keys: Any, *, actor: str) -> list[Any]:
        w.recomputed.append(list(keys))
        return [object()] * len(keys)

    monkeypatch.setattr(kind_records, "kinds_open", kinds_open)
    monkeypatch.setattr(operator_edges, "edge_rows_out", edge_rows_out)
    monkeypatch.setattr(kind_status, "recompute", recompute)
    return w


def _after(keys: list[str], hypotheses: tuple[str, ...] = ()) -> int:
    """How many status sets `after_experiments` answers."""
    return len(
        asyncio.run(
            kind_status.after_experiments("o", "n", keys, actor="agent:a", hypotheses=hypotheses)
        )
    )


def test_after_experiments_recomputes_targets_in_batches_of_edge_keys(after: _After) -> None:
    assert _after(["exp:a"]) == 250
    assert after.edge_reads == [["exp:a"]]
    assert [len(part) for part in after.recomputed] == [100, 100, 50]
    # Every live edge's hypothesis once, in key order; a removed edge reaches none.
    flat = [k for part in after.recomputed for k in part]
    assert flat == sorted(flat) and len(set(flat)) == 250 and "hyp:removed" not in flat


def test_after_experiments_recomputes_hypotheses_without_an_edge_read(after: _After) -> None:
    assert _after([], (HYP,)) == 1
    assert after.edge_reads == [] and after.recomputed == [[HYP]]
    # With the gate closed nothing is read or written.
    after.open = False
    after.recomputed.clear()
    assert _after(["exp:a"], (HYP,)) == 0
    assert after.edge_reads == [] and after.recomputed == []
