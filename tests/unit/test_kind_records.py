"""`hypothesis.record`, `requirement.record` and `experiment.record` over stubbed planes:
the row, then the writer's own record, then the watched edges, in that order; a re-record
that states no status names no stated field, which the record write keeps; reserved caller
tags dropped; the gate and a key of another type refused before any write; and a
hypothesis's status recomputed when it was stated, or when the writer's row was not live
and assessed before. An experiment's evidence edges: one insert for every change, a
planned experiment refused an outcome, a tested key the caller cannot read reported
missing, a restated edge a hypothesis does not read (a recompute failed) set again, a
writer's rerun restating its outcomes, any other call telling a new assessment by what
the record holding the live edge's assessment held, so a resend after a failed insert
restates it, another writer's same result does not and a record the caller cannot read
tells nothing, and a status the row's own write set answered.
The memory.set stub stores the tags `carry_state` gives over the head, so the
state a write carries is what is checked."""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi import HTTPException
from pydantic import ValidationError as PydanticValidationError

from server.core.ch import sequential_reads_active
from server.core.errors import OverloadedError, ValidationError
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, row_in_read_scope
from server.memory.api.models_kinds import (
    ExperimentRecordInput,
    HypothesisRecordInput,
    RequirementRecordInput,
    StatusSet,
)
from server.memory.app import kind_records, upstream_settle
from server.memory.domain import record_kinds as rk
from server.memory.store import operator_edges
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

KEY = "hyp:ledger-latency"


class _World:
    """What the stubs read and what they saw written, in order."""

    def __init__(self) -> None:
        self.events: list[str] = []
        self.head: SimpleNamespace | None = None
        self.prior = False  # the writer holds an active record at the key
        self.sets: list[Any] = []
        self.stored_tags: list[list[str]] = []
        self.owned: list[frozenset[str]] = []
        self.records: list[Any] = []
        self.edges: list[dict[str, Any]] = []
        self.recomputed: list[list[str]] = []
        self.recompute_writers: list[Any] = []
        self.recompute_fails = 0
        self.recompute_tags: list[str] | None = None  # the status tags a recompute writes
        self.head_reads: list[tuple[Any, bool]] = []  # each head read's identity, sequential
        self.prior_fields: dict[str, Any] | None = None  # the record the write superseded
        # The assessment id the record write keeps or mints (`records._with_assessment`).
        self.assessment = "a-80"
        # The assessed fields of a record holding each assessment id, any writer's or key's,
        # and the user who wrote each record ('-' when absent: a team's).
        self.assessments: dict[str, dict[str, str]] = {}
        self.assessment_users: dict[str, str] = {}
        self.assessment_reads: list[tuple[set[str], bool]] = []  # ids read, sequential
        self.held: list[dict[str, Any]] = []  # stored evidence edges out of the experiment
        self.unreadable: set[str] = set()  # tested keys the caller cannot read
        self.hypothesis_tags: dict[str, list[str]] = {}  # each tested key's row, by key
        self.edge_reads = 0
        self.sequential: list[tuple[str, bool]] = []  # each edge and heads read, sequential
        self.link_calls: list[list[dict[str, Any]]] = []
        self.link_fails = False
        self.flags: list[tuple[bool, bool]] = []  # each record write's retire and raise
        self.closings: list[list[str]] = []  # the keys of each ClickHouse record closing


def _row(
    tags: list[str], *, status: str = "active", memory_type: str = "hypothesis"
) -> SimpleNamespace:
    return SimpleNamespace(
        memory_type=memory_type, status=status, tombstoned_at=None, tags=list(tags)
    )


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    import server.memory.app.kind_status as kind_status
    import server.memory.app.ops as ops
    import server.memory.app.records as records
    import server.memory.app.write as write

    w = _World()

    async def kinds_open() -> bool:
        return True

    async def writer_heads(org: str, ns: str, recs: dict[str, Any]) -> dict[str, Any]:
        w.head_reads += [(rec["_identity"], sequential_reads_active()) for rec in recs.values()]
        return {} if w.head is None else {key: w.head for key in recs}

    async def check_edges(org: str, writer: Any, wanted: Any, text: str, *, op: str) -> Any:
        return upstream_settle.DependsOnCheck()

    async def nothing(*_a: Any, **_k: Any) -> None:
        return None

    async def checked_text(org: str, ns: str, text: str, **kw: Any) -> tuple[str, list[str]]:
        return "", []

    async def memory_set(inp: Any) -> Any:
        w.events.append("set")
        w.sets.append(inp)
        w.owned.append(rk._OWNED.get())
        # What memory.set stores over the writer's head.
        tags = rk.carry_state(inp.tags, w.head.tags if w.head is not None else ())
        w.stored_tags.append(tags)
        w.head = _row(tags, memory_type=inp.memory_type)
        return SimpleNamespace(memory_id="m-1")

    async def record_write(
        inp: Any, *, retire_unless_live: bool = False, raise_pending: bool = True
    ) -> Any:
        w.events.append("record")
        w.records.append(inp)
        w.flags.append((retire_unless_live, raise_pending))
        fields = {name: f.value for name, f in inp.fields.items()}
        return SimpleNamespace(
            record_id="rec-1",
            superseded_record_id="rec-0" if w.prior else "",
            _fields=fields | {"assessment_id": w.assessment},
            _prior_fields=w.prior_fields,
        )

    async def link_edge(*rows: dict[str, Any]) -> None:
        w.events.append("edge")
        w.link_calls.append(list(rows))
        if w.link_fails:
            raise RuntimeError("ClickHouse is down")
        w.edges += rows

    async def author_rows_out(
        org: str, ns: str, keys: list[str], *, relations: Any, ch: Any = None
    ) -> list[dict[str, Any]]:
        w.edge_reads += 1
        w.sequential.append(("edges", sequential_reads_active()))
        return [r for r in w.held if r["from_key"] in keys and r["relation"] in relations]

    async def assessed_fields(
        org: str, ns: str, schema: str, ids: Any, *, scope: Any, ch: Any = None
    ) -> dict[str, dict[str, str]]:
        assert schema == rk.KINDS["experiment"].schema
        w.assessment_reads.append((set(ids), sequential_reads_active()))
        return {
            a: w.assessments[a]
            for a in ids
            if a in w.assessments and row_in_read_scope(scope, w.assessment_users.get(a, "-"), "-")
        }

    async def kind_heads(org: str, ns: str, keys: list[str], *, scope: Any) -> list[Any]:
        w.sequential.append(("heads", sequential_reads_active()))
        return [
            SimpleNamespace(
                memory_key=k,
                memory_type="hypothesis",
                user_id="-",
                session_id="-",
                tags=tuple(w.hypothesis_tags.get(k, ())),
            )
            for k in keys
            if k not in w.unreadable
        ]

    async def recompute(
        org: str, ns: str, keys: list[str], *, actor: str, writer: Any = None
    ) -> list[StatusSet]:
        w.events.append("recompute")
        w.recomputed.append(list(keys))
        w.recompute_writers.append(writer)
        if w.recompute_fails:
            w.recompute_fails -= 1
            raise RuntimeError("ClickHouse is down")
        if w.recompute_tags is not None and w.head is not None:
            w.head = _row(rk.with_status(w.head.tags, None) + w.recompute_tags)
        return []

    monkeypatch.setattr(kind_records, "kinds_open", kinds_open)
    monkeypatch.setattr(kind_records, "writer_heads", writer_heads)
    monkeypatch.setattr(upstream_settle, "check_edges", check_edges)
    monkeypatch.setattr(kind_records, "ensure_kind_schema", nothing)
    monkeypatch.setattr(kind_records, "checked_text", checked_text)

    async def closing(org: str, ns: str, keys: list[str], **kw: Any) -> None:
        w.closings.append(list(keys))

    monkeypatch.setattr(kind_records, "tombstone_kind_records", closing)
    monkeypatch.setattr(write, "handle_memory_set", memory_set)
    monkeypatch.setattr(records, "write_record", record_write)
    monkeypatch.setattr(ops, "link_edge", link_edge)
    monkeypatch.setattr(kind_status, "recompute", recompute)
    monkeypatch.setattr(operator_edges, "author_rows_out", author_rows_out)
    monkeypatch.setattr(kind_records, "kind_heads", kind_heads)
    monkeypatch.setattr(kind_records, "assessed_fields", assessed_fields)
    return w


def _hypothesis(**kw: Any) -> Any:
    body = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "name": "Ledger latency",
        "claim": "The ledger read keeps p99 under 50 ms",
        "refutation_criterion": "p99 above 50 ms at 2,000 rps",
        **kw,
    }
    return asyncio.run(kind_records.handle_hypothesis_record(HypothesisRecordInput(**body)))


def _requirement(**kw: Any) -> Any:
    body = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "name": "Ledger p99",
        "statement": "The ledger read answers within 50 ms at p99",
        **kw,
    }
    return asyncio.run(kind_records.handle_requirement_record(RequirementRecordInput(**body)))


EXP = "exp:latency-run"


def _experiment(**kw: Any) -> Any:
    body = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "name": "Latency run",
        "tried": "Replayed the ledger trace at 2,000 rps",
        "result": "p99 was 80 ms",
        "status": "done",
        **kw,
    }
    return asyncio.run(kind_records.handle_experiment_record(ExperimentRecordInput(**body)))


def _held(
    to_key: str,
    relation: str,
    *,
    tombstoned: bool = False,
    assessed: str = "a-80",
    linked: bool = False,
    author: str = "agent:a",
) -> dict[str, Any]:
    """A stored edge out of the experiment, written by an experiment.record call whose
    record's assessment id was `assessed`, or with `linked` by memory.link, which names
    none."""
    at = datetime(2026, 1, 1)
    return {
        "from_key": EXP,
        "to_key": to_key,
        "relation": relation,
        "author": author,
        "evidence": [] if linked else ["experiment.record", f"assessed:{assessed}"],
        "created_at": at,
        "declared_at": at,
        "tombstoned_at": at if tombstoned else None,
    }


def _edges(rows: list[dict[str, Any]]) -> list[tuple[str, str, bool]]:
    return [(r["to_key"], r["relation"], r["tombstoned_at"] is not None) for r in rows]


def _record_values(w: _World) -> dict[str, Any]:
    return {name: f.value for name, f in w.records[-1].fields.items()}


def test_hypothesis_record_writes_row_record_and_edges_in_order(world: _World) -> None:
    out = _hypothesis(depends_on=["fact:ledger-sla"], status="open")
    assert world.events == ["set", "record", "edge", "recompute"]
    row = world.sets[0]
    assert (row.memory_key, row.memory_type, row.source_trace) == (KEY, "hypothesis", "hypothesis")
    assert row.value == (
        "The ledger read keeps p99 under 50 ms\nShown wrong if: p99 above 50 ms at 2,000 rps"
    )
    record = world.records[0]
    assert (record.schema_name, record.memory_key, record.agent) == ("hypothesis", KEY, "a")
    values = _record_values(world)
    assert values["name"] == "Ledger latency" and values["rationale"] is None
    assert values["stated_status"] == "open" and values["stated_at"]
    assert [(e["from_key"], e["to_key"], e["relation"]) for e in world.edges] == [
        (KEY, "fact:ledger-sla", "depends_on")
    ]
    assert out.memory_key == KEY and out.memory_id == "m-1" and out.record_id == "rec-1"
    assert out.depends_on_linked == ["fact:ledger-sla"] and out.watches_upstream
    assert out.kind_state.kind == "hypothesis" and out.superseded_prior is False


def test_the_record_is_closed_after_its_write_when_the_writers_row_went_first(
    world: _World,
) -> None:
    """ClickHouse alone: the record write's `retire_unless_live` has no effect, and a
    closing statement after it retires the record if the writer's row was deleted before the
    record landed."""
    _hypothesis()
    assert world.flags == [(True, False)]  # read only under Postgres
    assert world.closings == [[KEY]]


def test_under_postgres_the_record_write_itself_keeps_no_head_for_a_deleted_row(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under Postgres the record write's transaction checks the writer's row
    (`retire_unless_live`), and no ClickHouse closing follows it: the head and the job are
    what retire the record."""
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)
    _hypothesis()
    assert world.flags == [(True, False)] and world.closings == []


def _publication_pending(monkeypatch: pytest.MonkeyPatch) -> None:
    """Under Postgres: memory.set stores the row, then answers its publication pending, as
    for a 'high' row the lanes have not published by its lease's end."""
    import server.memory.app.write as write
    from server.core import pg, pg_lease

    stored = write.handle_memory_set

    async def pending_set(inp: Any) -> Any:
        await stored(inp)
        raise pg_lease.PublicationPending()

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(write, "handle_memory_set", pending_set)


def test_under_postgres_a_pending_row_still_gets_its_record_edges_and_status(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when memory.set's PublicationPending skips the record, the edges or the status,
    reads the row's state for an answer it does not give, or the op answers anything but the
    pending naming its key and record once they are written."""
    from server.core import pg_lease

    _publication_pending(monkeypatch)
    with pytest.raises(pg_lease.PublicationPending) as pending:
        _hypothesis(depends_on=["fact:ledger-sla"], status="open")
    assert pending.value.code == "PUBLICATION_PENDING"
    assert (pending.value.extra["memory_key"], pending.value.extra["record_id"]) == (KEY, "rec-1")
    assert world.events == ["set", "record", "edge", "recompute"]
    assert len(world.head_reads) == 1  # the writer's head before its write
    assert world.flags == [(True, False)] and world.closings == []
    world.head = None  # the requirement's key holds no row
    with pytest.raises(pg_lease.PublicationPending):
        _requirement(derived_from=["policy:ledger"])
    assert world.events[4:] == ["set", "record", "edge"]


def test_under_postgres_a_pending_experiment_still_writes_its_evidence(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when memory.set's PublicationPending skips the experiment's outcome edges or
    the status of the hypotheses they reach, which come after its record."""
    from server.core import pg_lease

    _publication_pending(monkeypatch)
    with pytest.raises(pg_lease.PublicationPending):
        _experiment(tests=[{"key": "hyp:a", "outcome": "refutes"}])
    assert world.events == ["set", "record", "edge", "recompute"]
    assert _edges(world.edges) == [("hyp:a", "refutes", False)]
    assert world.recomputed == [["hyp:a"]]


def test_a_name_with_no_letter_or_digit_and_no_key_is_refused(world: _World) -> None:
    with pytest.raises(HTTPException) as e:
        _hypothesis(name="?! —")
    assert e.value.status_code == 400 and e.value.detail["code"] == "MISSING_IDENTITY_FIELD"
    assert world.events == []
    assert _hypothesis(name="?! —", memory_key="hyp:mine").memory_key == "hyp:mine"


@pytest.mark.parametrize(
    ("record", "blank"),
    [(_hypothesis, "name"), (_hypothesis, "claim"), (_requirement, "statement")],
)
def test_whitespace_alone_is_refused_before_any_write(
    world: _World, record: Any, blank: str
) -> None:
    with pytest.raises(PydanticValidationError) as e:
        record(memory_key="k:x", **{blank: " \t\n "})
    assert [err["loc"] for err in e.value.errors()] == [(blank,)]
    assert world.events == []
    # Text around the words is dropped.
    record(memory_key="k:x", **{blank: "  Ledger p99  "})
    assert _record_values(world)[blank] == "Ledger p99"


def test_a_re_record_without_status_keeps_the_stated_status(world: _World) -> None:
    world.prior = True
    world.head = _row(["kind-status:refuted", "kind-status-by:writer"])
    out = _hypothesis(rationale="Measured on staging")
    # No stated field is named, so the record write keeps the writer's
    # (test_record_identity.py).
    assert set(world.records[-1].fields) == {"name", "claim", "refutation_criterion", "rationale"}
    # A live, assessed row keeps its tags: no recompute.
    assert world.recomputed == [] and out.superseded_prior is True
    assert world.stored_tags[-1] == ["kind-status:refuted", "kind-status-by:writer"]


def test_a_re_record_never_restores_a_set_aside_row(world: _World) -> None:
    aside = ["set-aside:priority", "set-aside-on:2026-12-15"]
    world.head = _row(["kind-status:open", "kind-status-by:writer", *aside])
    _hypothesis(tags=["set-aside:scope", "perf"], status="supported")
    assert not world.owned[-1] & set(rk.SET_ASIDE_FAMILY)
    assert (
        set(aside) <= set(world.stored_tags[-1]) and "set-aside:scope" not in world.stored_tags[-1]
    )


def test_a_key_holding_another_type_is_refused(world: _World) -> None:
    world.head = _row(["perf"], memory_type="semantic")
    with pytest.raises(ValidationError) as e:
        _hypothesis()
    assert e.value.extra["reason"] == "field_invalid" and e.value.extra["field"] == "memory_key"
    assert world.events == []


@pytest.mark.parametrize("head", [None, ["kind-status:supported", "kind-status-by:exp:a"]])
def test_reserved_caller_tags_are_dropped(world: _World, head: list[str] | None) -> None:
    # Over no live row the write owns the status family; a caller's status tag still goes.
    world.head = None if head is None else _row(head, status="superseded")
    _hypothesis(tags=["Kind-Status:refuted", "kind-status:refuted", "set-aside:scope", "perf"])
    assert world.sets[0].tags == ["perf"]
    assert world.stored_tags[0] == ["perf"]


def test_the_gate_refuses_before_any_write(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    async def closed() -> bool:
        return False

    monkeypatch.setattr(kind_records, "kinds_open", closed)
    for record in (_hypothesis, _requirement, _experiment):
        with pytest.raises(OverloadedError) as e:
            record()
        assert e.value.status_code == 503 and e.value.extra["retry_after_s"] == 30
    assert world.events == []


def test_requirement_record_writes_derived_from_edges(world: _World) -> None:
    out = _requirement(depends_on=["fact:sla"], derived_from=["doc:contract", "fact:sla"])
    assert [(e["to_key"], e["relation"]) for e in world.edges] == [
        ("fact:sla", "depends_on"),
        ("doc:contract", "derived_from"),
        ("fact:sla", "derived_from"),
    ]
    assert out.memory_key == "req:ledger-p99"
    assert out.depends_on_linked == ["fact:sla", "doc:contract"]
    assert world.sets[0].memory_type == "requirement" and world.recomputed == []
    assert "stated_status" not in world.records[0].fields


def test_record_edges_carry_no_explanation(world: _World) -> None:
    _requirement(depends_on=["fact:sla"], derived_from=["doc:contract"])
    world.head = None  # the hypothesis is recorded at a key of its own
    _hypothesis(depends_on=["fact:sla"])
    assert {e["explanation"] for e in world.edges} == {""}
    assert [e["evidence"] for e in world.edges] == [
        ["requirement.record"],
        ["requirement.record"],
        ["hypothesis.record"],
    ]


@pytest.mark.parametrize(
    ("head", "recomputes"),
    [
        (None, True),
        (_row(["kind-status:refuted", "kind-status-by:exp:a"], status="superseded"), True),
        (_row(["kind-status:supported", "kind-status-by:writer"]), False),
    ],
)
def test_a_writers_first_record_recomputes_its_key(
    world: _World, head: SimpleNamespace | None, recomputes: bool
) -> None:
    world.head = head
    _hypothesis()
    assert world.recomputed == ([[KEY]] if recomputes else [])
    if head is not None and head.status == "superseded":
        # Written without the retired row's status, owning the family with no tag of it.
        assert world.owned[0] == frozenset(rk.STATUS_FAMILY)
        assert not any(t.startswith(rk.STATUS_FAMILY) for t in world.stored_tags[0])


def test_a_retried_first_record_after_a_failed_recompute_recomputes(world: _World) -> None:
    world.recompute_fails = 1
    with pytest.raises(RuntimeError):
        _hypothesis()
    # The first call left a live row with no kind-status-by: tag.
    assert world.head is not None and not rk.tag_value(world.head.tags, rk.STATUS_BY)
    _hypothesis()
    assert world.recomputed == [[KEY], [KEY]]


def test_record_kind_reads_the_writers_head_sequentially(world: _World) -> None:
    _hypothesis()
    # The head read before the write and the read-back after it.
    assert [sequential for _, sequential in world.head_reads] == [True, True]


def test_the_writers_own_row_is_recomputed_and_answered_by_its_identity(
    world: _World,
) -> None:
    # However many rows the key holds, the recompute reads the writer's row and the
    # answer reads it back by its identity.
    world.recompute_tags = ["kind-status:refuted", "kind-status-by:writer"]
    out = _hypothesis(user_id="u9", session_id="s9", status="refuted")
    mine = ("a", "u9", "s9")
    assert world.recompute_writers == [mine]
    assert [identity for identity, _ in world.head_reads] == [mine, mine]
    assert (out.kind_state.status, out.kind_state.status_by) == ("refuted", "writer")


def test_a_stated_status_is_the_servers_time_and_writer(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(kind_records, "writer_actor", lambda: "user:maya")
    before = datetime.now(UTC)
    _hypothesis(status="refuted")
    values = _record_values(world)
    assert values["stated_by"] == "user:maya"
    assert datetime.fromisoformat(values["stated_at"]) >= before.replace(microsecond=0)


def test_an_experiment_row_holds_its_status_and_writes_its_evidence(world: _World) -> None:
    world.head = _row(["kind-status:planned", "set-aside:scope"], memory_type="experiment")
    out = _experiment(tests=[{"key": "hyp:a", "outcome": "refutes"}], evidence_refs=["run-7"])
    assert world.events == ["set", "record", "edge", "recompute"]
    # The row's status replaces the head's; its set-aside tag is kept.
    assert world.owned[0] == frozenset({rk.STATUS})
    assert sorted(world.stored_tags[0]) == ["kind-status:done", "set-aside:scope"]
    assert (world.sets[0].memory_key, world.sets[0].memory_type) == (EXP, "experiment")
    values = _record_values(world)
    assert values["status"] == "done" and values["evidence_refs"] == "run-7"
    assert values["tests"] == '[{"key": "hyp:a", "outcome": "refutes"}]'
    assert _edges(world.edges) == [("hyp:a", "refutes", False)]
    # The edge names the record's assessment id: no text of the call.
    assert world.edges[0]["evidence"] == ["experiment.record", "assessed:a-80"]
    assert world.recomputed == [["hyp:a"]]
    assert out.edges_written == 1 and out.tests_missing == []


def test_experiment_record_reads_its_edges_and_tested_heads_sequentially(
    world: _World,
) -> None:
    # Both decide what it writes: a lagging replica could miss an edge or a hypothesis.
    _experiment(tests=[{"key": "hyp:a", "outcome": "refutes"}])
    assert world.sequential == [("edges", True), ("heads", True)]


def test_an_inconclusive_outcome_is_a_tests_edge(world: _World) -> None:
    _experiment(status="planned", result="", tests=[{"key": "hyp:a", "outcome": "inconclusive"}])
    assert _edges(world.edges) == [("hyp:a", "tests", False)]


def test_planned_with_an_outcome_is_refused(world: _World) -> None:
    for outcome in ("supports", "refutes"):
        with pytest.raises(ValidationError) as e:
            _experiment(status="planned", tests=[{"key": "hyp:a", "outcome": outcome}])
        assert e.value.status_code == 422
        assert (e.value.extra["reason"], e.value.extra["field"]) == ("planned_has_outcome", "tests")
    assert world.events == []


def test_a_planned_re_record_over_a_live_outcome_is_refused(world: _World) -> None:
    world.held = [_held("hyp:a", "refutes")]
    with pytest.raises(ValidationError) as e:
        _experiment(status="planned")
    assert (e.value.extra["reason"], e.value.extra["field"]) == ("planned_has_outcome", "status")
    assert "memory.link(tombstone=true)" in e.value.message
    assert world.events == []
    # A removed outcome, or an inconclusive one, leaves nothing to stand.
    world.held = [_held("hyp:a", "refutes", tombstoned=True), _held("hyp:b", "tests")]
    _experiment(status="planned")
    assert world.events[:2] == ["set", "record"]


def test_a_tested_key_named_twice_or_the_experiments_own_is_refused(world: _World) -> None:
    for tests in (
        [{"key": "hyp:a", "outcome": "supports"}, {"key": "hyp:a", "outcome": "refutes"}],
        [{"key": EXP, "outcome": "supports"}],
    ):
        with pytest.raises(ValidationError) as e:
            _experiment(tests=tests)
        assert (e.value.extra["reason"], e.value.extra["field"]) == ("field_invalid", "tests")
    assert world.events == []


def test_a_repeated_outcome_with_the_same_result_writes_no_edge(world: _World) -> None:
    world.held = [_held("hyp:a", "refutes")]
    world.hypothesis_tags = {"hyp:a": ["kind-status:refuted", f"kind-status-by:{EXP}"]}
    world.prior = True
    world.prior_fields = {"status": "done", "result": "p99 was 80 ms", "evidence_refs": ""}
    out = _experiment(conditions="Staging", tests=[{"key": "hyp:a", "outcome": "refutes"}])
    assert world.link_calls == [] and world.recomputed == []
    assert out.edges_written == 0 and out.status_set == []
    # The edge names this record's assessment: nothing to read.
    assert world.assessment_reads == []


def test_a_retried_experiment_after_a_failed_recompute_recomputes(world: _World) -> None:
    # The first call's edge landed, then its recompute failed: H still reads the status an
    # earlier experiment set. The resend writes no edge and sets H's status.
    world.recompute_fails = 1
    with pytest.raises(RuntimeError):
        _experiment(tests=[{"key": "hyp:a", "outcome": "refutes"}])
    assert _edges(world.edges) == [("hyp:a", "refutes", False)]
    world.held = [_held("hyp:a", "refutes")]
    world.hypothesis_tags = {"hyp:a": ["kind-status:supported", "kind-status-by:exp:other"]}
    world.prior = True
    world.prior_fields = {"status": "done", "result": "p99 was 80 ms", "evidence_refs": ""}
    world.link_calls.clear()
    world.recomputed.clear()
    out = _experiment(tests=[{"key": "hyp:a", "outcome": "refutes"}])
    assert world.link_calls == [] and world.recomputed == [["hyp:a"]]
    assert out.edges_written == 0
    # An inconclusive outcome that replaced this experiment's refutation: H still names it.
    world.held = [_held("hyp:a", "tests")]
    world.hypothesis_tags = {"hyp:a": ["kind-status:refuted", f"kind-status-by:{EXP}"]}
    world.recomputed.clear()
    _experiment(tests=[{"key": "hyp:a", "outcome": "inconclusive"}])
    assert world.link_calls == [] and world.recomputed == [["hyp:a"]]
    # Once H names no status by it, the inconclusive outcome stands with nothing to set.
    world.hypothesis_tags = {"hyp:a": ["kind-status:supported", "kind-status-by:exp:other"]}
    world.recomputed.clear()
    _experiment(tests=[{"key": "hyp:a", "outcome": "inconclusive"}])
    assert world.recomputed == []


def test_a_done_record_that_tests_nothing_reads_no_edges(world: _World) -> None:
    _experiment()
    assert world.edge_reads == 0 and world.events == ["set", "record"]
    _experiment(status="planned", result="")
    assert world.edge_reads == 1


def test_a_rerun_with_a_new_result_reasserts_its_outcome(world: _World) -> None:
    # A refuted H; another experiment supported it later. A runs again: its outcome is a
    # new assessment, written again and declared now, so H reads refuted by A.
    world.held = [_held("hyp:a", "refutes")]
    world.prior = True
    done = {"status": "done", "evidence_refs": ""}
    world.prior_fields = {**done, "result": "p99 was 80 ms", "assessment_id": "a-80"}
    world.assessment = "a-95"
    out = _experiment(result="p99 was 95 ms", tests=[{"key": "hyp:a", "outcome": "refutes"}])
    assert _edges(world.edges) == [("hyp:a", "refutes", False)]
    assert world.edges[0]["declared_at"] > world.held[0]["declared_at"]
    assert world.recomputed == [["hyp:a"]] and out.edges_written == 1
    # The edge names the superseded record's assessment, whose fields the call holds.
    assert world.assessment_reads == []
    # New evidence behind the same result is a rerun too.
    world.edges.clear()
    world.held = [_held("hyp:a", "refutes", assessed="a-95")]
    world.prior_fields = {**done, "result": "p99 was 95 ms", "assessment_id": "a-95"}
    world.assessment = "a-95-run-8"
    _experiment(
        result="p99 was 95 ms",
        evidence_refs=["run-8"],
        tests=[{"key": "hyp:a", "outcome": "refutes"}],
    )
    assert _edges(world.edges) == [("hyp:a", "refutes", False)]


def test_a_rerun_resent_after_a_failed_insert_writes_its_edge(world: _World) -> None:
    # The rerun's record lands, then its edge insert fails. The resend supersedes that
    # record, which holds the new result already, but the live edge still names the old
    # assessment, whose record held the old result: the outcome is written again.
    world.held = [_held("hyp:a", "refutes")]
    world.assessments = {"a-80": {"result": "p99 was 80 ms", "evidence_refs": ""}}
    world.prior = True
    done = {"status": "done", "evidence_refs": ""}
    world.prior_fields = {**done, "result": "p99 was 80 ms", "assessment_id": "a-80"}
    world.link_fails = True
    world.assessment = "a-95"
    rerun = {"result": "p99 was 95 ms", "tests": [{"key": "hyp:a", "outcome": "refutes"}]}
    with pytest.raises(RuntimeError):
        _experiment(**rerun)
    world.link_fails = False
    world.prior_fields = {**done, "result": "p99 was 95 ms", "assessment_id": "a-95"}
    world.link_calls.clear()
    out = _experiment(**rerun)
    assert [_edges(call) for call in world.link_calls] == [[("hyp:a", "refutes", False)]]
    assert world.edges[0]["evidence"] == ["experiment.record", "assessed:a-95"]
    assert world.recomputed == [["hyp:a"]] and out.edges_written == 1
    # Read sequentially, as the edges were: a lagging replica could miss the record.
    assert world.assessment_reads == [({"a-80"}, True)]
    # Once the edge names it, the same body writes nothing.
    world.held = [_held("hyp:a", "refutes", assessed="a-95")]
    world.hypothesis_tags = {"hyp:a": ["kind-status:refuted", f"kind-status-by:{EXP}"]}
    world.link_calls.clear()
    assert _experiment(**rerun).edges_written == 0 and world.link_calls == []


def test_another_writers_same_result_restates_nothing(world: _World) -> None:
    # Writer a's record refuted H, so the edge names a's assessment. Writer b records the
    # experiment with the same result: b's record holds an id of its own, but the edge's
    # stands for the same result, so it is no new assessment. As after memory.move, whose
    # edges name the source key's records. Another result is b's new assessment.
    world.held = [_held("hyp:a", "refutes", assessed="a-80")]
    world.hypothesis_tags = {"hyp:a": ["kind-status:refuted", f"kind-status-by:{EXP}"]}
    world.assessments = {"a-80": {"result": "p99 was 80 ms", "evidence_refs": ""}}
    world.assessment = "b-1"
    tests = [{"key": "hyp:a", "outcome": "refutes"}]
    out = _experiment(agent="b", tests=tests)
    assert out.edges_written == 0 and world.link_calls == [] and world.recomputed == []
    assert world.assessment_reads == [({"a-80"}, True)]
    world.assessment = "b-2"
    out = _experiment(agent="b", result="p99 was 95 ms", tests=tests)
    assert out.edges_written == 1
    assert world.edges[0]["evidence"] == ["experiment.record", "assessed:b-2"]


def test_a_writers_rerun_restates_an_edge_whose_record_holds_its_new_result(
    world: _World,
) -> None:
    # Writer a refuted H with one result; writer b recorded another, so the edge names b's
    # assessment; a later experiment supported H. a runs E again and gets b's result: a's
    # own result changed, so its outcome is a new assessment, declared now.
    world.held = [_held("hyp:a", "refutes", assessed="b-1")]
    world.hypothesis_tags = {"hyp:a": ["kind-status:supported", "kind-status-by:exp:later"]}
    world.assessments = {"b-1": {"result": "p99 was 95 ms", "evidence_refs": ""}}
    world.prior = True
    world.prior_fields = {
        "status": "done",
        "result": "p99 was 80 ms",
        "evidence_refs": "",
        "assessment_id": "a-80",
    }
    world.assessment = "a-95"
    out = _experiment(result="p99 was 95 ms", tests=[{"key": "hyp:a", "outcome": "refutes"}])
    assert out.edges_written == 1 and world.recomputed == [["hyp:a"]]
    assert world.edges[0]["evidence"] == ["experiment.record", "assessed:a-95"]
    assert world.edges[0]["declared_at"] > world.held[0]["declared_at"]
    # A rerun restates whatever the edge's record held: nothing is read.
    assert world.assessment_reads == []


def test_an_assessment_the_caller_cannot_read_is_restated(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # User u's record refuted H with the result user v sends, and v cannot read u's
    # record: whether the edge was written would tell v u's result, so it always is.
    world.held = [_held("hyp:a", "refutes", assessed="u-1")]
    world.hypothesis_tags = {"hyp:a": ["kind-status:refuted", f"kind-status-by:{EXP}"]}
    world.assessments = {"u-1": {"result": "p99 was 80 ms", "evidence_refs": ""}}
    world.assessment_users = {"u-1": "u"}
    world.assessment = "v-1"
    one_user = ReadFilters(scope="own_user", user_id="v", session_id=None)
    monkeypatch.setattr(kind_records, "request_scope", lambda: one_user)
    out = _experiment(user_id="v", tests=[{"key": "hyp:a", "outcome": "refutes"}])
    assert out.edges_written == 1
    assert world.edges[0]["evidence"] == ["experiment.record", "assessed:v-1"]
    assert world.assessment_reads == [({"u-1"}, True)]


def test_an_assessment_no_record_holds_is_restated(world: _World) -> None:
    # An erasure purged every record that held the edge's assessment: nothing tells what
    # it stood for, so the outcome is written again as this record's.
    world.held = [_held("hyp:a", "refutes", assessed="a-80")]
    world.hypothesis_tags = {"hyp:a": ["kind-status:refuted", f"kind-status-by:{EXP}"]}
    world.assessment = "b-1"
    out = _experiment(tests=[{"key": "hyp:a", "outcome": "refutes"}])
    assert out.edges_written == 1
    assert world.edges[0]["evidence"] == ["experiment.record", "assessed:b-1"]


def _field_rows(rec: int, namespace: str, values: dict[str, str]) -> list[dict[str, Any]]:
    """The field rows of experiment record `rec`."""
    return [
        {
            "org": "o",
            "namespace": namespace,
            "schema_name": rk.KINDS["experiment"].schema,
            "record_id": str(uuid.UUID(int=rec)),
            "field_name": name,
            "field_type": "string",
            "value_string": value,
        }
        for name, value in values.items()
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_an_assessments_fields_are_read_from_any_record_holding_it(tmp_path: Path) -> None:
    # Two records of writer a hold one assessment (the second restated the first with the
    # same result), one of writer b at another key holds its own, and a record in another
    # namespace holds an id the read names. Each id named reads one record's fields; an id
    # no record of the namespace holds is missing.
    from server.memory.store import records

    ch = KeptCH(tmp_path, ddl("memory_record_fields"))
    first = {"assessment_id": "a-1", "result": "p99 80 ms", "evidence_refs": "", "tried": "x"}
    for rec, namespace, values in (
        (1, "n", first),
        (2, "n", first),
        (3, "n", {"assessment_id": "b-1", "result": "p99 95 ms", "evidence_refs": "run-8"}),
        (4, "other", {"assessment_id": "c-1", "result": "p99 99 ms", "evidence_refs": ""}),
    ):
        asyncio.run(ch.insert("loom.memory_record_fields", _field_rows(rec, namespace, values)))
    got = asyncio.run(
        records.assessed_fields(
            "o",
            "n",
            rk.KINDS["experiment"].schema,
            {"a-1", "b-1", "c-1"},
            scope=WHOLE_NAMESPACE,
            ch=ch,
        )
    )
    assert got == {
        "a-1": {"assessment_id": "a-1", "result": "p99 80 ms", "evidence_refs": ""},
        "b-1": {"assessment_id": "b-1", "result": "p99 95 ms", "evidence_refs": "run-8"},
    }


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_an_assessment_outside_the_scope_or_stamped_by_an_erasure_is_missing(
    tmp_path: Path,
) -> None:
    # User u's record and user v's each hold an assessment, and a record of v's whose field
    # rows an older build's erasure stamped holds a third. Under v's scope only v's live
    # record answers; under the whole namespace u's does too, and the stamped one never.
    from server.memory.store import records

    ch = KeptCH(tmp_path, ddl("memory_record_fields"), ddl("memory_records"))
    schema = rk.KINDS["experiment"].schema
    for rec, user, assessed in ((1, "u", "u-1"), (2, "v", "v-1"), (3, "v", "v-0")):
        values = {"assessment_id": assessed, "result": "p99 80 ms", "evidence_refs": ""}
        fields = _field_rows(rec, "n", values)
        if rec == 3:
            fields = [f | {"tombstoned_at": "2026-01-01 00:00:00"} for f in fields]
        asyncio.run(ch.insert("loom.memory_record_fields", fields))
        record = {
            "record_id": str(uuid.UUID(int=rec)),
            "org": "o",
            "namespace": "n",
            "schema_name": schema,
            "memory_key": EXP,
            "user_id": user,
        }
        asyncio.run(ch.insert("loom.memory_records", [record]))

    def read(scope: ReadFilters) -> set[str]:
        ids = {"u-1", "v-1", "v-0"}
        return set(asyncio.run(records.assessed_fields("o", "n", schema, ids, scope=scope, ch=ch)))

    assert read(ReadFilters(scope="own_user", user_id="v", session_id=None)) == {"v-1"}
    assert read(ReadFilters(scope="own_session", user_id="v", session_id="s")) == set()
    assert read(WHOLE_NAMESPACE) == {"u-1", "v-1"}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_an_assessment_reads_its_records_latest_rows(tmp_path: Path) -> None:
    # Record 1's result row was written ten times more (an insert retried), and a newer
    # version stamped record 3's rows, in parts the table never merges. Record 4's writer
    # left evidence_refs out. Each id reads its record's latest live rows, every one of
    # them, and record 4 reads without the field it never held.
    from server.memory.store import records

    unmerged = ddl("memory_record_fields").replace(
        "SETTINGS ", "SETTINGS max_bytes_to_merge_at_max_space_in_pool = 1, "
    )
    ch = KeptCH(tmp_path, unmerged)
    schema = rk.KINDS["experiment"].schema

    def values(assessed: str) -> dict[str, str]:
        return {"assessment_id": assessed, "result": "p99 80 ms", "evidence_refs": "run-8"}

    for rec in (1, 2, 3):
        fields = [f | {"version": 1} for f in _field_rows(rec, "n", values(f"{rec}"))]
        asyncio.run(ch.insert("loom.memory_record_fields", fields))
    retried = [f | {"version": 1} for f in _field_rows(1, "n", {"result": "p99 80 ms"})] * 10
    asyncio.run(ch.insert("loom.memory_record_fields", retried))
    stamped = [
        f | {"version": 2, "tombstoned_at": "2026-01-01 00:00:00"}
        for f in _field_rows(3, "n", values("3"))
    ]
    asyncio.run(ch.insert("loom.memory_record_fields", stamped))
    partial_values = {"assessment_id": "4", "result": "p99 80 ms"}
    asyncio.run(ch.insert("loom.memory_record_fields", _field_rows(4, "n", partial_values)))
    ids = {"1", "2", "3", "4"}
    got = asyncio.run(records.assessed_fields("o", "n", schema, ids, scope=WHOLE_NAMESPACE, ch=ch))
    assert got == {"1": values("1"), "2": values("2"), "4": partial_values}


def test_an_edge_memory_link_wrote_is_restated_on_a_changed_record(world: _World) -> None:
    # Such an edge asserts no result: the record this call superseded tells a rerun.
    world.held = [_held("hyp:a", "refutes", linked=True)]
    world.hypothesis_tags = {"hyp:a": ["kind-status:refuted", f"kind-status-by:{EXP}"]}
    world.prior = True
    world.prior_fields = {"status": "done", "result": "p99 was 80 ms", "evidence_refs": ""}
    tests = [{"key": "hyp:a", "outcome": "refutes"}]
    assert _experiment(tests=tests).edges_written == 0 and world.link_calls == []
    assert _experiment(result="p99 was 95 ms", tests=tests).edges_written == 1
    assert world.assessment_reads == []


def test_a_status_the_rows_write_set_is_answered(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    # E was deleted, so H reopened, and its refutes edge stands. Recording E again makes
    # it count: the liveness hook, inside the row's write, sets H refuted by E. The edge
    # stands and H reads it by the time the op looks, yet the call set H's status.
    import server.memory.app.kind_status as kind_status
    import server.memory.app.write as write

    def status_set(status: str) -> StatusSet:
        return StatusSet(
            memory_key="hyp:a",
            memory_id="m-h",
            agent="a",
            user_id="-",
            session_id="-",
            status=status,
            status_by=EXP,
            status_on="2026-12-16",
        )

    async def after_experiments(
        org: str, ns: str, keys: Any, *, hypotheses: Any, actor: str
    ) -> list[StatusSet]:
        return [status_set("refuted")]

    stored = write.handle_memory_set

    async def memory_set(inp: Any) -> Any:
        out = await stored(inp)
        await kind_status._heard("o", "n", [EXP], hypotheses=[], actor="agent:a")
        return out

    monkeypatch.setattr(kind_status, "after_experiments", after_experiments)
    monkeypatch.setattr(write, "handle_memory_set", memory_set)
    world.held = [_held("hyp:a", "refutes")]
    world.hypothesis_tags = {"hyp:a": ["kind-status:refuted", f"kind-status-by:{EXP}"]}
    world.prior = True
    world.prior_fields = {"status": "done", "result": "p99 was 80 ms", "evidence_refs": ""}
    out = _experiment(tests=[{"key": "hyp:a", "outcome": "refutes"}])
    assert world.link_calls == [] and world.recomputed == []
    assert out.status_set == [status_set("refuted")]
    # A row the op sets again after the hook is answered once, with the op's status.
    assert kind_status.merged([status_set("refuted")], [status_set("supported")]) == [
        status_set("supported")
    ]


def test_a_changed_outcome_tombstones_and_writes_in_one_insert(world: _World) -> None:
    world.held = [_held("hyp:a", "refutes"), _held("hyp:b", "supports")]
    tests = [{"key": "hyp:a", "outcome": "supports"}, {"key": "hyp:b", "outcome": "refutes"}]
    _experiment(tests=tests)
    assert [_edges(call) for call in world.link_calls] == [
        [
            ("hyp:a", "refutes", True),
            ("hyp:a", "supports", False),
            ("hyp:b", "supports", True),
            ("hyp:b", "refutes", False),
        ]
    ]
    assert world.recomputed == [["hyp:a", "hyp:b"]]
    # A failed insert lands none of its rows and sets no status.
    world.link_calls.clear()
    world.recomputed.clear()
    world.link_fails = True
    with pytest.raises(RuntimeError):
        _experiment(tests=tests)
    assert len(world.link_calls) == 1 and world.recomputed == []


def test_a_changed_outcome_removes_every_authors_row_of_the_one_it_replaces(
    world: _World,
) -> None:
    # Another author linked the same outcome: a tombstone of one row would leave the edge
    # live on the other's, and the hypothesis read as assessed both ways.
    world.held = [
        _held("hyp:a", "refutes"),
        _held("hyp:a", "refutes", author="human:eli"),
        _held("hyp:a", "refutes", author="agent:old", tombstoned=True),
    ]
    _experiment(tests=[{"key": "hyp:a", "outcome": "supports"}])
    ((*removed, wrote),) = world.link_calls
    assert sorted((r["relation"], r["author"]) for r in removed) == [
        ("refutes", "agent:a"),
        ("refutes", "human:eli"),
    ]
    assert all(r["tombstoned_at"] is not None for r in removed)
    assert (wrote["relation"], wrote["tombstoned_at"]) == ("supports", None)


def test_unlisted_hypotheses_keep_their_edges(world: _World) -> None:
    world.held = [_held("hyp:a", "refutes")]
    out = _experiment(tests=[{"key": "hyp:b", "outcome": "supports"}])
    assert _edges(world.edges) == [("hyp:b", "supports", False)]
    assert world.recomputed == [["hyp:b"]] and out.edges_written == 1


def test_an_unreadable_tested_key_is_missing(world: _World) -> None:
    world.unreadable = {"hyp:hidden"}
    tests = [{"key": "hyp:hidden", "outcome": "refutes"}, {"key": "hyp:a", "outcome": "supports"}]
    out = _experiment(tests=tests)
    assert out.tests_missing == ["hyp:hidden"]
    assert _edges(world.edges) == [("hyp:a", "supports", False)]
    assert world.recomputed == [["hyp:a"]]
    # The record keeps the writer's statement as given.
    assert [t["key"] for t in json.loads(_record_values(world)["tests"])] == ["hyp:hidden", "hyp:a"]
