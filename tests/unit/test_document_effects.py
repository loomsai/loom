"""`document_effects`: a route's documents are planned a few at a time over one read of
their parse records and inserted in waves, one insert per table a wave; a failure defers
anchoring and never fails the write, while a nested claim is raised."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import Any, cast

import pytest

from server.knowledge.app import anchoring, code_readers, document_effects
from server.knowledge.app.anchoring import AnchorOutcome, RevisionPlan
from server.knowledge.app.document_effects import WriteContext
from server.knowledge.app.source_claims import ClaimNested
from server.knowledge.domain.anchor_grammar import AnchorWarning
from server.knowledge.domain.anchor_rows import anchor_row
from server.knowledge.store.document_parses import ParseRow
from server.knowledge.store.documents import DocumentRow
from tests.unit.ch_fake import RecordingCH

pytestmark = pytest.mark.document_anchors

T0 = datetime(2026, 1, 5, 12, 0, tzinfo=UTC)
RECORDS = "FROM loom.document_parses FINAL"
OPEN_MARKS = "FROM loom.document_open_marks FINAL"


def _ctx(i: int, *, deleted: bool = False) -> WriteContext:
    row = DocumentRow(
        org="acme",
        namespace="docs",
        source_uri=f"doc://d{i}.md",
        doc_id=f"d{i}",
        content=f"# D{i}\n",
        version=1,
        ingested_at=T0,
    )
    if deleted:
        return WriteContext.deleted(row, route="knowledge.bulk_delete", actor="ada")
    return WriteContext("acme", "docs", row.source_uri, "knowledge.bulk_add", "ada", None, row)


def _plan_of(uri: str, *, parse: bool = True) -> RevisionPlan:
    """A plan that parses `uri` (one anchor row and its record), or that finds its record
    current (nothing to insert)."""
    anchor = anchor_row({"source_uri": uri, "anchor_key": "a1"}, version=1)
    record = cast(ParseRow, {"source_uri": uri})
    warning = AnchorWarning("no_repository_scope", declared=uri)
    return RevisionPlan(
        "docs",
        uri,
        anchors=[anchor] if parse else [],
        parse=record if parse else None,
        outcome=AnchorOutcome([warning]),
    )


class _Planner:
    """`plan_revision` and `delete_plan`: a plan per document, and how many ran at once."""

    def __init__(
        self, fail: dict[str, BaseException] | None = None, current: frozenset[str] = frozenset()
    ) -> None:
        self.fail = fail or {}
        self.current = current  # the documents whose record already describes them
        self.running = 0
        self.most = 0
        self.deleters: list[str] = []  # the writer each delete_plan was given

    async def plan(self, uri: str) -> RevisionPlan:
        self.running += 1
        self.most = max(self.most, self.running)
        await asyncio.sleep(0)
        self.running -= 1
        if uri in self.fail:
            raise self.fail[uri]
        return _plan_of(uri, parse=uri not in self.current)

    def install(self, monkeypatch: pytest.MonkeyPatch) -> _Planner:
        async def revision(row: DocumentRow, **_: Any) -> RevisionPlan:
            return await self.plan(row.source_uri)

        async def deleted(org: str, ns: str, uri: str, *, writer: str, **_: Any) -> RevisionPlan:
            self.deleters.append(writer)
            return await self.plan(uri)

        monkeypatch.setattr(anchoring, "plan_revision", revision)
        monkeypatch.setattr(anchoring, "delete_plan", deleted)
        return self


def _ch(monkeypatch: pytest.MonkeyPatch, records: Sequence[dict[str, Any]] = ()) -> RecordingCH:
    """A store whose parse record reads answer `records`, and which holds no open mark."""
    return RecordingCH().on(RECORDS, list(records)).on(OPEN_MARKS, []).install(monkeypatch)


def _inserts(ch: RecordingCH) -> list[tuple[str, int]]:
    return [(s.table or "", len(s.rows)) for s in ch.calls if s.kind == "insert"]


async def test_bulk_add_of_500_inserts_once_per_table_per_wave(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _ch(monkeypatch)
    planner = _Planner().install(monkeypatch)
    ctxs = [_ctx(i) for i in range(500)]
    outcomes = await document_effects.after_publish_many(ctxs)
    wave = [("loom.document_anchors", 100), ("loom.document_parses", 100)]
    assert _inserts(ch) == wave * 5  # anchors before each wave's parse records
    assert planner.most == document_effects.EFFECTS_CONCURRENCY
    assert [o.warnings[0].declared for o in outcomes] == [c.source_uri for c in ctxs]


async def test_a_metadata_write_inserts_no_parse_row(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _ch(monkeypatch)

    async def unchanged(row: DocumentRow, **_: Any) -> RevisionPlan:
        return RevisionPlan("docs", row.source_uri, anchors=[], parse=None, outcome=AnchorOutcome())

    monkeypatch.setattr(anchoring, "plan_revision", unchanged)
    assert await document_effects.after_publish(_ctx(1)) == AnchorOutcome()
    assert _inserts(ch) == []


def _unlinked(ch: RecordingCH) -> RecordingCH:
    """A delete reads its document's edges to end its replaces links."""
    return ch.on("FROM loom.document_links", [])


async def test_deletes_run_in_the_same_waves(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _unlinked(_ch(monkeypatch))
    planner = _Planner().install(monkeypatch)
    ctxs = [_ctx(i, deleted=True) for i in range(150)]
    await document_effects.after_delete_many(ctxs)
    assert set(planner.deleters) == {"ada"}  # the deleter writes the tombstones
    assert _inserts(ch) == [
        ("loom.document_anchors", 100),
        ("loom.document_parses", 100),
        ("loom.document_anchors", 50),
        ("loom.document_parses", 50),
    ]


async def test_a_failed_plan_defers_only_its_document_and_each_is_counted_by_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _unlinked(_ch(monkeypatch))
    failed = {"doc://d1.md": RuntimeError("index read failed")}
    _Planner(failed, current=frozenset({"doc://d3.md"})).install(monkeypatch)
    counted: list[tuple[str, int]] = []
    waits: list[float] = []

    def record(*, outcome: str, ms: float, rows_written: int) -> None:
        counted.append((outcome, rows_written))
        waits.append(ms)

    monkeypatch.setattr(document_effects, "record_document_anchoring", record)
    ctxs = [_ctx(0), _ctx(1), _ctx(2, deleted=True), _ctx(3)]
    outcomes = await document_effects.after_publish_many(ctxs)
    assert [len(o.warnings) for o in outcomes] == [1, 0, 1, 1]
    assert [o.deferred for o in outcomes] == [False, True, False, False]
    assert _inserts(ch) == [("loom.document_anchors", 2), ("loom.document_parses", 2)]
    assert counted == [("parsed", 2), ("deferred", 0), ("deleted", 2), ("restamped", 0)]
    # every document of a wave waited for the wave's plans and inserts
    assert len(set(waits)) == 1 and waits[0] > 0


async def test_a_failed_insert_defers_the_wave_and_the_write_stands(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Every document of the wave answers no warning, and one log line names the cause."""
    _ch(monkeypatch)
    _Planner().install(monkeypatch)

    async def refused(plans: Sequence[RevisionPlan], **_: Any) -> None:
        raise ConnectionError("ClickHouse went away")

    monkeypatch.setattr(anchoring, "write_plans", refused)
    with caplog.at_level(logging.WARNING, logger=document_effects.log.name):
        outcomes = await document_effects.after_publish_many([_ctx(i) for i in range(5)])
    assert outcomes == [AnchorOutcome(deferred=True)] * 5
    named = ", ".join(f"acme/docs/doc://d{i}.md" for i in range(3))
    assert [r.getMessage() for r in caplog.records] == [
        f"anchoring deferred for 5 documents ({named}): ConnectionError"
    ]


async def test_a_wave_reads_its_parse_records_once_and_hands_each_plan_its_own(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a plan reads its own record or open marks (a statement per document),
    or a wave's read hands a document another one's record."""
    record = {"source_uri": "doc://d1.md", "sections": [], "fm_links": [], "md_links": []}
    ch = _ch(monkeypatch, [dict(record)])
    seen: dict[str, ParseRow | None] = {}

    async def revision(row: DocumentRow, *, wave: anchoring.WaveReads, **_: Any) -> RevisionPlan:
        seen[row.source_uri] = wave.record(row.org, row.namespace, row.source_uri)
        return _plan_of(row.source_uri)

    async def deleted(org: str, ns: str, uri: str, *, wave: anchoring.WaveReads, **_: Any) -> Any:
        seen[uri] = wave.record(org, ns, uri)
        return _plan_of(uri)

    monkeypatch.setattr(anchoring, "plan_revision", revision)
    monkeypatch.setattr(anchoring, "delete_plan", deleted)
    ctxs = [_ctx(i, deleted=i == 2) for i in range(150)]
    await document_effects.after_publish_many(ctxs)
    reads = [c for c in ch.calls if c.kind != "insert" and RECORDS in c.sql]
    assert [len(c.params["uris"]) for c in reads] == [100, 50]  # one read a wave
    mark_reads = [c for c in ch.calls if c.kind != "insert" and OPEN_MARKS in c.sql]
    assert [len(c.params["docs"]) for c in mark_reads] == [100, 50]
    assert seen.pop("doc://d1.md") == record
    assert set(seen) == {c.source_uri for c in ctxs} - {"doc://d1.md"}
    assert set(seen.values()) == {None}


async def test_a_failed_record_read_defers_the_wave(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = RecordingCH().install(monkeypatch)  # the record read is unrouted: it fails
    planner = _Planner().install(monkeypatch)
    outcomes = await document_effects.after_publish_many([_ctx(i) for i in range(3)])
    assert outcomes == [AnchorOutcome(deferred=True)] * 3
    assert planner.most == 0 and _inserts(ch) == []


async def test_a_wave_asks_once_whether_the_writer_reads_a_code_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ch(monkeypatch)
    asked: list[str] = []

    async def reach(org: str, namespace: str, role: object) -> bool:
        asked.append(namespace)
        return True

    async def revision(row: DocumentRow, *, writer_reads: Any, **_: Any) -> RevisionPlan:
        assert await writer_reads("acme-billing")
        return _plan_of(row.source_uri)

    monkeypatch.setattr(code_readers, "row_reach", reach)
    monkeypatch.setattr(anchoring, "plan_revision", revision)
    settings_type = type(code_readers.settings)
    monkeypatch.setattr(settings_type, "auth_actually_required", lambda self: False)
    await document_effects.after_publish_many([_ctx(i) for i in range(3)])
    assert asked == ["acme-billing"]


@pytest.mark.parametrize("where", ["plan", "insert"])
async def test_a_nested_claim_is_raised_never_deferred(
    monkeypatch: pytest.MonkeyPatch, where: str
) -> None:
    _ch(monkeypatch)
    _Planner({"doc://d0.md": ClaimNested("nested")} if where == "plan" else {}).install(monkeypatch)
    if where == "insert":

        async def nested(plans: Sequence[RevisionPlan], **_: Any) -> None:
            raise ClaimNested("nested")

        monkeypatch.setattr(anchoring, "write_plans", nested)
    with pytest.raises(ClaimNested):
        await document_effects.after_publish_many([_ctx(0), _ctx(1)])


async def test_a_write_with_no_principal_on_an_authenticated_deployment_reads_as_a_worker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ch(monkeypatch)
    seen: list[object] = []

    async def revision(row: DocumentRow, *, writer_reads: object, **_: Any) -> RevisionPlan:
        seen.append(writer_reads)
        return _plan_of(row.source_uri)

    monkeypatch.setattr(anchoring, "plan_revision", revision)
    settings_type = type(code_readers.settings)
    monkeypatch.setattr(settings_type, "auth_actually_required", lambda self: True)
    await document_effects.after_publish(_ctx(0))
    monkeypatch.setattr(settings_type, "auth_actually_required", lambda self: False)
    await document_effects.after_publish(_ctx(1))
    assert seen[0] is None
    assert callable(seen[1])
