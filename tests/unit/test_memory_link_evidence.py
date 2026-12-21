"""memory.link carries its justification and canonicalizes the verb;
`contradicts` between two live memories opens a conflict, `refutes` opens none. An
evidence edge recomputes the status of the hypothesis it points at, by its canonical
`to_key`, or answers `status_deferred` while the kinds gate is closed; an outcome from an
experiment whose readable rows are all planned is refused; a re-link of a live evidence
edge keeps when it was declared, so it is no new assessment."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from server.memory.api.models_graph import MemoryLinkInput
from server.memory.domain.edge_relations import CANONICAL_RELATIONS, canonical_link_relation


@pytest.mark.parametrize(
    ("raw", "verb", "flip"),
    [
        ("contradicts", "contradicts", False),
        ("Conflicts With", "contradicts", False),
        ("contradicted_by", "contradicts", True),
        ("blocked_by", "blocks", True),
        ("replaces", "supersedes", False),
        ("driven_by", "derived_from", False),
        ("caused", "caused", False),
        ("causes", "caused", False),
        ("related", "related_to", False),
        ("supports", "supports", False),
        ("refutes", "refutes", False),
        ("Refute", "refutes", False),
        ("refuted_by", "refutes", True),
        ("tests", "tests", False),
        ("test", "tests", False),
        ("tested_by", "tests", True),
        ("disputes", "disputes", False),  # an unmapped verb stays its own
        ("some odd verb!", "some_odd_verb", False),  # unknown verbs pass through normalized
        ("", "", False),
    ],
)
def test_canonical_link_relation(raw: str, verb: str, flip: bool) -> None:
    assert canonical_link_relation(raw) == (verb, flip)
    if verb in CANONICAL_RELATIONS:
        # idempotent on its own output
        assert canonical_link_relation(verb) == (verb, False)


class _FakeCH:
    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    async def insert(self, table, rows, settings=None):
        assert table == "loom.operator_edges"
        self.rows.extend(rows)

    async def query_all(self, sql, params=None):
        return []  # no stored edge


def _link(fake: _FakeCH, **kw: Any):
    from server.memory.app import ops as h

    base: dict[str, Any] = {"org": "o", "namespace": "n", "from_key": "a", "to_key": "b"}
    base.update(kw)
    with patch("server.core.ch.get_client", return_value=fake):
        return asyncio.run(h.handle_memory_link(MemoryLinkInput(**base)))


def test_edge_row_carries_explanation_evidence_confidence_and_run() -> None:
    fake = _FakeCH()
    out = _link(
        fake,
        relation="Replaces",
        label="v2",
        explanation="The pinned image made the retry loop unnecessary.",
        evidence=["  CI green for 40 runs ", "", "x" * 600],
        confidence=0.85,
        run_id="r1",
    )
    assert out.linked is True and out.relation == "supersedes" and out.confidence == 0.85
    assert out.conflict_opened is False
    row = fake.rows[0]
    assert (row["from_key"], row["to_key"], row["relation"]) == ("a", "b", "supersedes")
    assert row["explanation"] == "The pinned image made the retry loop unnecessary."
    assert row["evidence"] == [
        "CI green for 40 runs",
        "x" * 500,
    ]  # trimmed, empties dropped, capped
    assert row["confidence"] == 0.85 and row["run_id"] == "r1" and row["weight"] == 1.0
    assert row["label"] == "v2" and row["tombstoned_at"] is None


def test_edge_row_declares_the_edge_at_its_write_time() -> None:
    # Fails when the row leaves `declared_at` out, or writes a column the stored edge is
    # not read with: a copy of a stored edge spreads the read row.
    from server.memory.app import ops as h
    from server.memory.store import operator_edges

    link = MemoryLinkInput(org="o", namespace="n", from_key="a", to_key="b")
    row = h.edge_row(link, "a", "b", "supports", "ana")
    assert row["created_at"] is not None and row["declared_at"] == row["created_at"]
    read = operator_edges._EDGE_ROWS_OUT_SQL.split("SELECT", 1)[1].split("FROM", 1)[0]
    assert set(row) == {"org", "namespace", *(c.strip() for c in read.split(","))}


def test_reversed_verb_flips_the_edge_direction() -> None:
    fake = _FakeCH()
    out = _link(fake, relation="blocked_by")  # "a is blocked by b" == "b blocks a"
    assert (out.from_key, out.to_key, out.relation) == ("b", "a", "blocks")
    assert (fake.rows[0]["from_key"], fake.rows[0]["to_key"]) == ("b", "a")


def test_defaults_read_as_before() -> None:
    fake = _FakeCH()
    out = _link(fake, relation="related", label="GDPR")
    row = fake.rows[0]
    assert row["explanation"] == "" and row["evidence"] == [] and row["confidence"] == 1.0
    assert row["run_id"] == "-" and out.relation == "related_to"
    assert out.watches_upstream is False and out.notes_settled == []


def test_bare_from_is_its_own_verb_and_raises_no_note() -> None:
    # Only verbs that say "rests on" fold onto the watched derived_from.
    fake = _FakeCH()
    out = _link(fake, relation="from")
    assert out.relation == "from" and out.watches_upstream is False


@pytest.mark.parametrize(
    ("kw", "field", "reason"),
    [
        ({"reaffirm": True, "tombstone": True}, "tombstone", "field_not_allowed"),
        ({"successor_key": "c"}, "successor_key", "field_not_allowed"),
        ({"reaffirm": True, "successor_key": "b"}, "successor_key", "field_invalid"),
    ],
)
def test_reaffirm_field_refusals_write_nothing(kw, field, reason) -> None:
    from server.core.errors import ValidationError

    fake = _FakeCH()
    with pytest.raises(ValidationError) as e:
        _link(fake, relation="depends_on", **kw)
    assert e.value.extra["field"] == field and e.value.extra["reason"] == reason
    assert fake.rows == []


def _memory(mid: str):
    return SimpleNamespace(memory_id=mid)


def test_contradicts_between_two_memories_opens_a_conflict() -> None:
    from server.memory import store as memory_repo
    from server.memory.app import conflicts

    fake = _FakeCH()
    calls: list[dict[str, Any]] = []

    async def get_by_key(ident, key, **kw):
        return {"a": _memory("id-a"), "b": _memory("id-b")}.get(key)

    async def mark(**kw):
        calls.append(kw)
        return "conflict"

    with (
        patch.object(memory_repo, "get_by_key", get_by_key),
        patch.object(conflicts, "mark_peers_conflicted", mark),
    ):
        out = _link(
            fake,
            relation="conflicts with",
            explanation="They name different default ports.",
            evidence=["8123 vs 9000"],
        )
    assert out.relation == "contradicts" and out.conflict_opened is True
    assert calls == [{"org": "o", "new_memory_id": "id-a", "peer_ids": ["id-b"], "namespace": "n"}]
    assert fake.rows[0]["relation"] == "contradicts"  # the edge is written regardless


@pytest.mark.parametrize(
    ("relation", "edge"),
    [("refutes", ("a", "b", "refutes")), ("refuted_by", ("b", "a", "refutes"))],
)
def test_refutes_writes_one_directional_edge_and_opens_no_conflict(
    relation: str, edge: tuple[str, str, str]
) -> None:
    from server.memory.app import ops

    async def no_conflict(*_: Any, **__: Any) -> bool:
        pytest.fail("a refutes edge must open no conflict")

    fake = _FakeCH()
    with patch.object(ops, "_open_conflict_for_edge", no_conflict):
        out = _link(fake, relation=relation)
    assert (out.from_key, out.to_key, out.relation) == edge
    assert out.conflict_opened is False and out.watches_upstream is False
    assert [(r["from_key"], r["to_key"], r["relation"]) for r in fake.rows] == [edge]


def test_contradicts_with_an_entity_endpoint_or_tombstone_opens_nothing() -> None:
    from server.memory import store as memory_repo
    from server.memory.app import conflicts

    calls: list[dict[str, Any]] = []

    async def get_by_key(ident, key, **kw):
        return _memory("id-a") if key == "a" else None  # "b" is a bare entity string

    async def mark(**kw):
        calls.append(kw)

    with (
        patch.object(memory_repo, "get_by_key", get_by_key),
        patch.object(conflicts, "mark_peers_conflicted", mark),
    ):
        out = _link(_FakeCH(), relation="contradicts")
        assert out.conflict_opened is False
        tomb = _link(_FakeCH(), relation="contradicts", tombstone=True)
        assert tomb.linked is False and tomb.conflict_opened is False
    assert calls == []


def test_contradicts_against_a_superseded_memory_opens_nothing() -> None:
    # "b" was superseded: the mark skips it and flags nothing, so no conflict opened.
    from server.memory import store as memory_repo

    fake = _FakeCH()

    async def get_by_key(ident, key, **kw):
        return _memory("id-" + key)

    read: list[list[str]] = []

    async def heads_by_ids(org, namespace, ids, **kw):
        read.append(list(ids))
        return {mid: SimpleNamespace(memory_id=mid, status="superseded") for mid in ids}

    written: list[list[str]] = []

    async def write(org, ids, update, **kw):
        written.append(list(ids))
        return len(ids)

    with (
        patch.object(memory_repo, "get_by_key", get_by_key),
        patch.object(memory_repo, "heads_by_ids", heads_by_ids),
        patch.object(memory_repo, "write_versions_by_ids", write),
    ):
        out = _link(fake, relation="contradicts")
    assert out.linked is True and out.conflict_opened is False and len(fake.rows) == 1
    # The peer was read, found superseded and left as it is.
    assert read == [["id-b"]] and written == []


def test_conflict_marking_failure_keeps_the_edge() -> None:
    from server.memory import store as memory_repo
    from server.memory.app import conflicts

    fake = _FakeCH()

    async def get_by_key(ident, key, **kw):
        return _memory("id-" + key)

    async def mark(**kw):
        raise RuntimeError("ch hiccup")

    with (
        patch.object(memory_repo, "get_by_key", get_by_key),
        patch.object(conflicts, "mark_peers_conflicted", mark),
    ):
        out = _link(fake, relation="contradicts")
    assert out.linked is True and out.conflict_opened is False and len(fake.rows) == 1


def test_provenance_link_model_carries_the_justification() -> None:
    from server.memory.api.models_lifecycle import MemoryProvenanceLink

    link = MemoryProvenanceLink(direction="out", memory_key="b")
    assert (link.explanation, link.evidence, link.confidence, link.author, link.run_id) == (
        "",
        [],
        1.0,
        "",
        "",
    )


def test_empty_relation_is_stored_as_related_to_and_flagged() -> None:
    """An edge without a verb is a co-occurrence; loom stores
    the honest fallback and says so, so the ledger can count the habit."""
    fake = _FakeCH()
    out = _link(fake, relation="")
    assert out.relation == "related_to" and out.relation_defaulted is True
    assert fake.rows[0]["relation"] == "related_to"
    sharp = _link(_FakeCH(), relation="supports")
    assert sharp.relation_defaulted is False


@pytest.mark.parametrize(
    ("raw", "verb", "flip"),
    [
        ("precedes", "precedes", False),
        ("before", "precedes", False),
        ("followed_by", "precedes", False),
        ("after", "precedes", True),
        ("follows", "precedes", True),
        ("preceded_by", "precedes", True),
    ],
)
def test_temporal_order_verbs_canonicalize_to_precedes(raw: str, verb: str, flip: bool) -> None:
    assert canonical_link_relation(raw) == (verb, flip)
    assert "precedes" in CANONICAL_RELATIONS


def _edges(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Each edge once out of the rows written, as the store reads them: FINAL keeps each
    author's last row, and `collapse` takes the author rows as one edge."""
    from server.memory.store import operator_edges

    final = {(r["from_key"], r["to_key"], r["relation"], r["author"]): r for r in rows}
    return operator_edges.collapse(list(final.values()))


class _Evidence:
    """The kinds gate, the experiment rows the caller reads at `from_key`, the stored
    edges, and the keys each recompute was asked for."""

    def __init__(self) -> None:
        self.open = True
        self.heads: list[SimpleNamespace] = []
        self.recomputed: list[list[str]] = []
        self.gate_reads = 0
        self.sequential: list[bool] = []  # each read of the source's rows, sequential
        self.stored: list[dict[str, Any]] = []  # every edge row written, in order
        self.edge_reads: list[bool] = []  # each read of the stored edges, sequential


@pytest.fixture
def evidence(monkeypatch: pytest.MonkeyPatch) -> _Evidence:
    from server.memory.api.models_kinds import StatusSet
    from server.memory.app import kind_records, kind_status, ops
    from server.memory.store import operator_edges

    w = _Evidence()

    async def kinds_open() -> bool:
        w.gate_reads += 1
        return w.open

    async def kind_heads(org: str, ns: str, keys: list[str], *, scope: Any) -> list[Any]:
        from server.core.ch import sequential_reads_active

        w.sequential.append(sequential_reads_active())
        return list(w.heads)

    async def recompute(org: str, ns: str, keys: list[str], *, actor: str) -> list[StatusSet]:
        w.recomputed.append(list(keys))
        return [
            StatusSet(
                memory_key=k,
                memory_id="m-h",
                agent="a",
                user_id="-",
                session_id="-",
                status="refuted",
                status_by="exp:a",
                status_on="2026-12-16",
            )
            for k in keys
        ]

    async def edge_rows_out(
        org: str, ns: str, keys: list[str], *, relations: Any
    ) -> list[dict[str, Any]]:
        from server.core.ch import sequential_reads_active

        w.edge_reads.append(sequential_reads_active())
        rows = [r for r in w.stored if r["from_key"] in keys and r["relation"] in relations]
        return _edges(rows)

    monkeypatch.setattr(kind_records, "kinds_open", kinds_open)
    monkeypatch.setattr(ops, "kind_heads", kind_heads)
    monkeypatch.setattr(kind_status, "recompute", recompute)
    monkeypatch.setattr(operator_edges, "edge_rows_out", edge_rows_out)
    return w


def _head(*tags: str, memory_type: str = "experiment") -> SimpleNamespace:
    return SimpleNamespace(memory_type=memory_type, tags=tags)


def test_an_evidence_link_recomputes_its_target(evidence: _Evidence) -> None:
    fake = _FakeCH()
    out = _link(fake, from_key="exp:a", to_key="hyp:x", relation="refutes")
    assert evidence.recomputed == [["hyp:x"]]
    assert [s.memory_key for s in out.status_set] == ["hyp:x"]
    assert out.model_dump()["status_set"][0]["status_by"] == "exp:a"
    # A removal recomputes too, with no planned check.
    evidence.heads = [_head("kind-status:planned")]
    _link(fake, from_key="exp:a", to_key="hyp:x", relation="refutes", tombstone=True)
    assert evidence.recomputed == [["hyp:x"], ["hyp:x"]]


@pytest.mark.parametrize("relation", ["refute", "Refutes", "supports", "validates", "tests"])
def test_a_synonym_relation_triggers_the_recompute(evidence: _Evidence, relation: str) -> None:
    _link(_FakeCH(), from_key="exp:a", to_key="hyp:x", relation=relation)
    assert evidence.recomputed == [["hyp:x"]]


def test_a_reversed_verb_recomputes_the_canonical_target(evidence: _Evidence) -> None:
    fake = _FakeCH()
    out = _link(fake, from_key="hyp:x", to_key="exp:a", relation="refuted_by")
    assert (out.from_key, out.to_key, out.relation) == ("exp:a", "hyp:x", "refutes")
    assert evidence.recomputed == [["hyp:x"]]


def test_a_re_link_of_an_evidence_edge_recomputes(evidence: _Evidence) -> None:
    fake = _FakeCH()
    for _ in range(2):
        _link(fake, from_key="exp:a", to_key="hyp:x", relation="supports")
    assert len(fake.rows) == 2 and evidence.recomputed == [["hyp:x"], ["hyp:x"]]


def test_a_re_link_of_a_live_evidence_edge_is_no_new_assessment(
    evidence: _Evidence, monkeypatch: pytest.MonkeyPatch
) -> None:
    # E1 supports H on day 1 and E2 refutes H on day 2: H reads refuted by E2. Linking E1
    # to H again on day 3 is no new evidence, so H still reads refuted by E2.
    from datetime import datetime, timedelta

    from server.memory.app import kind_status, ops
    from server.memory.store import operator_edges
    from tests.unit.kinds_rows import head

    days = iter(datetime(2026, 12, d) for d in range(1, 10))
    monkeypatch.setattr(ops, "naive_utc_now", lambda: next(days))
    hyp = head("hypothesis", memory_key="hyp:x", memory_id="m-h")
    exps = [head("experiment", memory_key=k, memory_id=k) for k in ("exp:1", "exp:2")]
    read: list[tuple[str, str]] = []

    async def recompute(org: str, ns: str, keys: list[str], *, actor: str) -> list[Any]:
        # The status the real derivation gives from the stored live edges.
        live = [r for r in _edges(evidence.stored) if r["tombstoned_at"] is None]
        edges = [operator_edges.as_edge(r) for r in live if r["to_key"] in keys]
        win = kind_status._winners([hyp], edges, [hyp, *exps], [])[hyp.memory_id]
        assert win is not None
        read.append((win.key, win.outcome))
        return []

    monkeypatch.setattr(kind_status, "recompute", recompute)
    fake = _FakeCH()
    evidence.stored = fake.rows
    for source, relation in (("exp:1", "supports"), ("exp:2", "refutes"), ("exp:1", "supports")):
        _link(fake, from_key=source, to_key="hyp:x", relation=relation)
    assert read == [("exp:1", "supported"), ("exp:2", "refuted"), ("exp:2", "refuted")]
    first, _, again = fake.rows
    assert again["declared_at"] == first["declared_at"] < again["created_at"]
    assert again["created_at"] - first["created_at"] == timedelta(days=2)
    # Read sequentially: a lagging replica could miss the edge a retry repeats.
    assert evidence.edge_reads == [True, True, True]


def test_a_re_link_of_an_edge_declared_before_the_column_keeps_its_date(
    evidence: _Evidence,
) -> None:
    # An edge written before `declared_at` existed holds NULL, which the status dates at
    # the end of its write's second: the re-link keeps that time, not its own.
    from datetime import datetime

    from server.core.datetimes import end_of_second
    from server.memory.app import kind_status
    from server.memory.store import operator_edges
    from tests.unit.kinds_rows import head

    written = datetime(2026, 1, 1, 9, 30, 5)
    stored = {
        "from_key": "exp:a",
        "to_key": "hyp:x",
        "relation": "supports",
        "evidence": [],
        "author": "ana",
        "run_id": "-",
        "created_at": written,
        "tombstoned_at": None,
        "declared_at": None,
    }
    evidence.stored = [stored]
    fake = _FakeCH()
    _link(fake, from_key="exp:a", to_key="hyp:x", relation="supports")
    assert fake.rows[0]["declared_at"] == end_of_second(written)
    # The status reads one assessment time before and after the re-link.
    hyp = head("hypothesis", memory_key="hyp:x", memory_id="m-h")
    exp = head("experiment", memory_key="exp:a", memory_id="m-e")
    dated = [
        kind_status._winners([hyp], [operator_edges.as_edge(r)], [hyp, exp], [])["m-h"]
        for r in (stored, fake.rows[0])
    ]
    assert dated[0] is not None and dated[1] is not None and dated[0].at == dated[1].at


def test_a_relink_of_a_removed_evidence_edge_declares_it_again(evidence: _Evidence) -> None:
    fake = _FakeCH()
    evidence.stored = fake.rows
    _link(fake, from_key="exp:a", to_key="hyp:x", relation="supports")
    _link(fake, from_key="exp:a", to_key="hyp:x", relation="supports", tombstone=True)
    _link(fake, from_key="exp:a", to_key="hyp:x", relation="supports")
    first, removed, again = fake.rows
    assert again["declared_at"] == again["created_at"] > first["declared_at"]
    # A removal reads no stored edge.
    assert removed["tombstoned_at"] is not None and len(evidence.edge_reads) == 2


def test_a_reaffirm_of_an_evidence_edge_is_refused_before_any_write(
    evidence: _Evidence, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core.errors import ValidationError
    from server.memory.store import operator_edges

    async def no_edges(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(operator_edges, "watched_edge_rows", no_edges)
    fake = _FakeCH()
    with pytest.raises(ValidationError) as e:
        _link(fake, from_key="exp:a", to_key="hyp:x", relation="refutes", reaffirm=True)
    assert e.value.extra["reason"] == "edge_raises_no_note"
    assert fake.rows == [] and evidence.recomputed == []


@pytest.mark.parametrize("relation", ["refutes", "supports", "validates"])
def test_link_refutes_from_a_recorded_planned_experiment_is_refused(
    evidence: _Evidence, relation: str
) -> None:
    from server.core.errors import ValidationError

    evidence.heads = [_head("kind-status:planned"), _head("perf", memory_type="semantic")]
    fake = _FakeCH()
    with pytest.raises(ValidationError) as e:
        _link(fake, from_key="exp:a", to_key="hyp:x", relation=relation)
    assert (e.value.extra["reason"], e.value.extra["field"]) == ("planned_has_outcome", "relation")
    assert fake.rows == [] and evidence.recomputed == []


@pytest.mark.parametrize(
    "heads",
    [
        [],  # no row the caller can read
        [_head("perf", memory_type="semantic")],  # a fact assesses nothing
        [_head()],  # an experiment with no status tag reads done
        [_head("kind-status:planned"), _head("kind-status:done")],
    ],
)
def test_an_outcome_from_a_source_that_is_not_all_planned_is_written(
    evidence: _Evidence, heads: list[SimpleNamespace]
) -> None:
    evidence.heads = heads
    fake = _FakeCH()
    _link(fake, from_key="exp:a", to_key="hyp:x", relation="refutes")
    assert len(fake.rows) == 1 and evidence.recomputed == [["hyp:x"]]


def test_the_planned_check_reads_the_source_sequentially(evidence: _Evidence) -> None:
    # A lagging replica could still show an experiment just recorded done as planned.
    evidence.heads = [_head("kind-status:done")]
    _link(_FakeCH(), from_key="exp:a", to_key="hyp:x", relation="refutes")
    assert evidence.sequential == [True]


def test_link_tests_from_a_planned_experiment_is_written(evidence: _Evidence) -> None:
    evidence.heads = [_head("kind-status:planned")]
    fake = _FakeCH()
    _link(fake, from_key="exp:a", to_key="hyp:x", relation="tests")
    assert [r["relation"] for r in fake.rows] == ["tests"]
    assert evidence.recomputed == [["hyp:x"]]


def test_an_evidence_link_with_the_gate_closed_defers(evidence: _Evidence) -> None:
    from server.observability.budget_shape import current_budget_shape

    evidence.open = False
    evidence.heads = [_head("kind-status:planned")]
    fake = _FakeCH()

    async def link() -> Any:
        out = await _ops().handle_memory_link(
            MemoryLinkInput(
                org="o", namespace="n", from_key="exp:a", to_key="hyp:x", relation="refutes"
            )
        )
        return out, current_budget_shape()

    with patch("server.core.ch.get_client", return_value=fake):
        out, shape = asyncio.run(link())
    # Written, with no planned check and no status set.
    assert len(fake.rows) == 1 and evidence.recomputed == []
    assert out.status_deferred is True and out.model_dump()["status_deferred"] is True
    assert "status_set" not in out.model_dump() and shape == "evidence"


def test_a_link_without_evidence_has_no_status_fields_in_its_json(evidence: _Evidence) -> None:
    out = _link(_FakeCH(), from_key="exp:a", to_key="fact:b", relation="related_to")
    assert evidence.gate_reads == 0 and evidence.recomputed == []
    dumped = out.model_dump(mode="json")
    assert "status_set" not in dumped and "status_deferred" not in dumped
    assert "status_set" not in out.model_dump_json()


def _ops() -> Any:
    from server.memory.app import ops

    return ops
