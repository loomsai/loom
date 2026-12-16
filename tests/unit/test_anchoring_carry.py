"""A move carries a document's code state to where it went, and a restore revives the code
state its delete left: the anchor rows, the parse record and the open marks, in one wave.
A failure of either leaves the move or the restore standing.

A defect these fail on: a restore that revives nothing when its delete's effects ran in
the second after the one the document's tombstone was stored in (that column keeps
seconds, the effects' tombstones milliseconds), one that revives a row an earlier text
change tombstoned or an episode an older delete closed, one that revives a parse record
whose anchors the tombstone purge took (the record would read current with none), a
carried mark that keeps its old address, a source mark of a page without anchors left
behind by its move or not reopened by its restore, one not reopened by a restore past
the purge horizon, a restore that revives the record naming a document's decisions and
leaves the rests_on edges its delete ended, and a carry that fails the move it follows."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.knowledge.app import anchoring, document_effects
from server.knowledge.app.document_effects import WriteContext
from server.knowledge.app.mark_writes import WavePlan
from server.knowledge.domain import marks
from server.knowledge.domain.anchor_rows import AnchorRow, anchor_row
from server.knowledge.domain.marks import Close, Mark, PartChange
from server.knowledge.store import document_anchors, document_links, document_marks, document_parses
from server.knowledge.store.document_links import LinkRow
from server.knowledge.store.documents import DocumentRow

pytestmark = pytest.mark.document_anchors

ORG = "acme"
NS, URI = "docs", "doc://guide.md"
OPENED = datetime(2026, 11, 2, 9)
# the delete's clock read and the instant its effects ran: in the next second
DELETED = datetime(2026, 11, 2, 12, 0, 0, 950_000)
EFFECTS = datetime(2026, 11, 2, 12, 0, 1, 20_000)
RESTORED_AT = datetime(2026, 11, 3, 8)


def _doc(**fields: Any) -> DocumentRow:
    base: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "source_uri": URI,
        "doc_id": "d1",
        "content": "# Guide\n",
        "version": 10,
        "ingested_at": OPENED,
        "actor": "human:ada",
        "revision": 3,
    }
    return DocumentRow(**(base | fields))


def _row(key: str, tombstoned_at: datetime | None, **fields: Any) -> AnchorRow:
    return anchor_row(
        version=100,
        org=ORG,
        namespace=NS,
        source_uri=URI,
        anchor_key=key,
        code_namespace="acme-billing",
        path="src/billing.py",
        qualified_name="charge",
        anchored_commit="a" * 40,
        baseline_commit="a" * 40,
        tombstoned_at=tombstoned_at,
        **fields,
    )


def _mark(key: str, mark_id: str) -> Mark:
    change = PartChange(
        key=key,
        kind="symbol",
        channel="inline",
        declared="src/billing.py#charge",
        state="changed",
        change_kind="body",
        commit="c" * 40,
        author="ada",
        place=None,
        was=None,
        repo_id="0123456789",
        code_namespace="acme-billing",
    )
    m = marks.raise_parts(
        None,
        [change],
        namespace=NS,
        source_uri=URI,
        cause="code",
        section_key="s1",
        section_path=("Guide",),
        section_sha256="h1",
        at=OPENED,
        mark_id=mark_id,
    )
    assert m is not None
    return replace(m, version=7)


def _source_mark(edge_id: str) -> Mark:
    """A page's source mark, one open part for the source behind edge `edge_id`."""
    change = PartChange(
        key=edge_id,
        kind="derived_from",
        channel="",
        declared="",
        state="revised",
        change_kind="",
        commit="",
        author="",
        place=None,
        was=None,
        revision_used=3,
        revision_now=4,
    )
    m = marks.raise_parts(
        None,
        [change],
        namespace=NS,
        source_uri=URI,
        cause="source",
        section_key="",
        section_path=(),
        section_sha256="",
        at=OPENED,
        mark_id="s1",
    )
    assert m is not None
    return replace(m, version=7)


DECISION = "team-arch/decision:" + "a" * 16


def _decision_mark() -> Mark:
    """A document's decision mark, one open part for the decision it rests on."""
    change = PartChange(
        key=DECISION,
        kind="decision",
        channel="frontmatter",
        declared="",
        state="revised",
        change_kind="revised",
        commit="",
        author="",
        place=None,
        was=None,
        revision_used=3,
        revision_now=4,
    )
    m = marks.raise_parts(
        None,
        [change],
        namespace=NS,
        source_uri=URI,
        cause="decision",
        section_key="",
        section_path=(),
        section_sha256="",
        at=OPENED,
        mark_id="m-decision",
    )
    assert m is not None
    return replace(m, version=7)


def _rests_on(edge_id: str, tombstoned_at: datetime) -> LinkRow:
    ns, _, key = DECISION.partition("/")
    return document_links.link_row(
        org=ORG,
        namespace=NS,
        source_uri=URI,
        kind="rests_on",
        edge_id=edge_id,
        target_namespace=ns,
        target_uri=key,
        target_revision=3,
        checked_at=OPENED,
        tombstoned_at=tombstoned_at,
    )


def _closed(m: Mark, how: str, at: datetime) -> Mark:
    close = Close(how=how, by="human:ada", by_kind="person", channel="", at=at)  # type: ignore[arg-type]
    out = marks.close_parts(m, {p["key"] for p in m.parts}, close)
    assert out is not None
    return out


def _record(tombstoned_at: datetime | None) -> dict[str, Any]:
    return {
        "org": ORG,
        "namespace": NS,
        "source_uri": URI,
        "doc_version": 9,
        "repo_ids": ["0123456789"],
        "tombstoned_at": tombstoned_at,
        "version": 200,
    }


@pytest.fixture
def waves(monkeypatch: pytest.MonkeyPatch) -> list[WavePlan]:
    written: list[WavePlan] = []

    async def write_wave(plan: WavePlan, *, at: datetime | None = None) -> None:
        written.append(plan)

    monkeypatch.setattr(anchoring, "write_wave", write_wave)
    return written


def _held(
    monkeypatch: pytest.MonkeyPatch,
    rec: dict[str, Any] | None,
    rows: list[AnchorRow],
    open_marks: Sequence[Mark] = (),
    history: Sequence[Mark] = (),
    edges: Sequence[LinkRow] = (),
) -> list[tuple[str, str]]:
    """The document's record, anchor rows, open marks, closed episodes and edges (each
    edge's newest version), as read under its claim; the documents whose open marks were
    read, filled as they are."""
    marks_read: list[tuple[str, str]] = []

    async def held(org: str, ns: str, uri: str, *, with_tombstones: bool) -> Any:
        kept = [r for r in rows if with_tombstones or r["tombstoned_at"] is None]
        return rec, kept

    async def open_of(org: str, docs: Sequence[tuple[str, str]]) -> dict[Any, list[Mark]]:
        marks_read.extend(docs)
        return {d: list(open_marks) for d in docs}

    async def closed_by_delete(
        org: str, ns: str, uri: str, since: datetime, **_: Any
    ) -> list[Mark]:
        # the statement's filter: the episodes closed `document_deleted` at or after `since`
        return [
            m
            for m in history
            if m.closed_how == "document_deleted"
            and m.closed_at is not None
            and m.closed_at >= since
        ]

    async def of_documents(
        org: str, docs: Sequence[tuple[str, str]], *, kinds: Any, include_ended: bool = False
    ) -> list[LinkRow]:
        return [
            e for e in edges if e["kind"] in kinds and (include_ended or e["tombstoned_at"] is None)
        ]

    monkeypatch.setattr(anchoring, "_held_record", held)
    monkeypatch.setattr(document_marks, "open_of_documents", open_of)
    monkeypatch.setattr(document_marks, "closed_by_delete", closed_by_delete)
    monkeypatch.setattr(document_links, "of_documents", of_documents)
    return marks_read


async def test_a_restore_revives_what_its_delete_left_when_the_effects_ran_a_second_later(
    monkeypatch: pytest.MonkeyPatch, waves: list[WavePlan]
) -> None:
    """The document's tombstone keeps 12:00:00 (the delete read 12:00:00.950), its effects
    tombstoned at 12:00:01.020: exactly what those effects wrote comes back."""
    deleted_row = _row("k1", EFFECTS)
    text_change = _row("k0", DELETED - timedelta(milliseconds=650))  # an earlier write's
    by_delete = _closed(_mark("k1", "e1"), "document_deleted", EFFECTS)
    by_text = _closed(_mark("k2", "e2"), "text_changed", EFFECTS)
    by_older_delete = _closed(_mark("k3", "e3"), "document_deleted", OPENED)
    _held(
        monkeypatch,
        _record(EFFECTS),
        [deleted_row, text_change],
        history=[by_delete, by_text, by_older_delete],
    )
    tomb = _doc(superseded_at=DELETED.replace(microsecond=0))
    restored = _doc(version=12, agent="w", user_id="ada")
    await anchoring.revive(tomb, restored, actor="human:ada", at=RESTORED_AT)
    (wave,) = waves
    (row,) = wave.anchors
    assert (row["anchor_key"], row["tombstoned_at"]) == ("k1", None)
    assert row["baseline_commit"] == "a" * 40 and row["version"] > deleted_row["version"]
    (rec,) = wave.parses
    assert (rec["tombstoned_at"], rec["doc_version"]) == (None, 12)
    (t,) = wave.marks.transitions
    assert (t.before, t.after.mark_id, t.after.open) == (None, "e1", True)
    assert t.identity == document_marks.DocIdentity("w", "ada", "-")
    assert [p["closed_at"] for p in t.after.parts] == [None]
    assert wave.touched == {(ORG, "acme-billing")}


async def test_a_record_an_older_delete_tombstoned_revives_nothing(
    monkeypatch: pytest.MonkeyPatch, waves: list[WavePlan]
) -> None:
    """A record tombstoned before the document's own tombstone is an older delete's (this
    delete's effects did not run): nothing of it comes back, and no code episode once the
    record is purged."""
    older = DELETED - timedelta(days=1)
    _held(
        monkeypatch,
        _record(older),
        [_row("k1", older)],
        history=[_closed(_mark("k1", "e1"), "document_deleted", older)],
    )
    tomb = _doc(superseded_at=DELETED.replace(microsecond=0))
    await anchoring.revive(tomb, _doc(version=12), actor="human:ada", at=RESTORED_AT)
    _held(monkeypatch, None, [], history=[_closed(_mark("k1", "e1"), "document_deleted", EFFECTS)])
    await anchoring.revive(tomb, _doc(version=12), actor="human:ada", at=RESTORED_AT)
    assert waves == []


async def test_a_restore_near_the_tombstone_purge_revives_nothing(
    monkeypatch: pytest.MonkeyPatch, waves: list[WavePlan]
) -> None:
    """Six days after the delete the purge, paging each table on its own, may have taken
    the anchors and left the record: nothing comes back, and the restore's effects parse
    the text again. A second sooner, all of it is still there and comes back."""
    history = [_closed(_mark("k1", "e1"), "document_deleted", EFFECTS)]
    tomb = _doc(superseded_at=DELETED.replace(microsecond=0))
    _held(monkeypatch, _record(EFFECTS), [], history=history)  # the anchors were purged
    await anchoring.revive(
        tomb, _doc(version=12), actor="human:ada", at=EFFECTS + timedelta(days=6)
    )
    assert waves == []
    _held(monkeypatch, _record(EFFECTS), [_row("k1", EFFECTS)], history=history)
    sooner = EFFECTS + timedelta(days=6, seconds=-1)
    await anchoring.revive(tomb, _doc(version=12), actor="human:ada", at=sooner)
    (wave,) = waves
    assert ([r["anchor_key"] for r in wave.anchors], len(wave.parses)) == (["k1"], 1)


async def test_a_move_carries_rows_record_and_open_marks_where_it_went(
    monkeypatch: pytest.MonkeyPatch, waves: list[WavePlan]
) -> None:
    live = _row("k1", None, mark_id="e1")
    open_mark = _mark("k1", "e1")
    _held(monkeypatch, _record(None), [live], open_marks=[open_mark])
    dst = _doc(namespace="notes", version=20)
    await anchoring.carry_code_state(_doc(), dst, actor="human:ada", at=RESTORED_AT)
    (wave,) = waves
    copy, tomb = wave.anchors
    assert (copy["namespace"], copy["source_uri"], copy["tombstoned_at"]) == ("notes", URI, None)
    assert copy["baseline_commit"] == "a" * 40
    assert (tomb["namespace"], tomb["tombstoned_at"]) == (NS, RESTORED_AT)
    carried, closed = wave.marks.transitions
    assert carried.before is None and carried.after.namespace == "notes"
    assert carried.after.mark_id != "e1" and copy["mark_id"] == carried.after.mark_id
    assert (closed.before, closed.after.closed_how) == (open_mark, "moved")
    (rec,) = wave.parses
    assert (rec["namespace"], rec["doc_version"]) == ("notes", 20)
    assert wave.marks.raised == 0  # a carried mark opens no part


async def test_a_move_carries_the_source_mark_of_a_page_without_anchors(
    monkeypatch: pytest.MonkeyPatch, waves: list[WavePlan]
) -> None:
    """A page built from sources holds its source mark without any anchor: the move
    carries it with the parts keyed by the copied edges' ids and closes it `moved` where
    the page was, and reads no anchor row."""
    rec = _record(None) | {"repo_ids": [], "explicit_anchors": 0}
    open_mark = _source_mark("e1")

    async def records(org: str, ns: str, uris: Sequence[str]) -> dict[str, Any]:
        return {URI: rec} if ns == NS else {}

    async def open_of(org: str, docs: Sequence[tuple[str, str]]) -> dict[Any, list[Mark]]:
        return {(NS, URI): [open_mark]} if (NS, URI) in docs else {}

    async def no_rows(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("a record without anchors holds no anchor row")

    monkeypatch.setattr(document_parses, "records", records)
    monkeypatch.setattr(document_marks, "open_of_documents", open_of)
    monkeypatch.setattr(document_anchors, "for_documents", no_rows)
    edge = document_links.link_row(
        org=ORG, namespace="notes", source_uri=URI, kind="derived_from", edge_id="e9"
    )
    dst = _doc(namespace="notes", version=20)
    await anchoring.carry_code_state(
        _doc(), dst, actor="human:ada", at=RESTORED_AT, edges=[edge], edge_ids={"e1": "e9"}
    )
    (wave,) = waves
    assert wave.links == [edge] and wave.anchors == []
    carried, closed = wave.marks.transitions
    assert (carried.before, carried.after.namespace, carried.after.cause) == (
        None,
        "notes",
        "source",
    )
    assert [(p["key"], p["closed_at"]) for p in carried.after.parts] == [("e9", None)]
    assert (closed.before, closed.after.closed_how) == (open_mark, "moved")
    assert [p["key"] for p in closed.after.parts] == ["e1"]
    (moved,) = wave.parses
    assert (moved["namespace"], moved["doc_version"]) == ("notes", 20)


async def test_a_restore_reopens_the_source_mark_its_delete_closed_without_anchors(
    monkeypatch: pytest.MonkeyPatch, waves: list[WavePlan]
) -> None:
    """The delete tombstoned no anchor row of a page built from sources, and closed its
    source mark with its record: the restore opens that mark again, reading the episodes
    the delete closed and no open mark (the restore's effects read those)."""
    by_delete = _closed(_source_mark("e1"), "document_deleted", EFFECTS)
    rec = _record(EFFECTS) | {"repo_ids": [], "explicit_anchors": 0}
    marks_read = _held(monkeypatch, rec, [], history=[by_delete])
    tomb = _doc(superseded_at=DELETED.replace(microsecond=0))
    await anchoring.revive(tomb, _doc(version=12), actor="human:ada", at=RESTORED_AT)
    assert marks_read == []
    (wave,) = waves
    assert wave.anchors == [] and len(wave.parses) == 1
    (t,) = wave.marks.transitions
    assert (t.before, t.after.mark_id, t.after.open) == (None, "s1", True)
    assert [p["closed_at"] for p in t.after.parts] == [None]


async def test_a_restore_past_the_purge_horizon_reopens_the_source_mark_alone(
    monkeypatch: pytest.MonkeyPatch, waves: list[WavePlan]
) -> None:
    """Seven days after the delete the purge took the page's record and anchor rows: no
    code episode opens again and the restore's effects parse the text anew, but the source
    mark its delete closed opens again (no purge takes an episode), and one an older
    delete closed does not."""
    history = [
        _closed(_source_mark("e1"), "document_deleted", EFFECTS),
        _closed(_mark("k1", "e2"), "document_deleted", EFFECTS),
        _closed(replace(_source_mark("e0"), mark_id="s0"), "document_deleted", OPENED),
    ]
    _held(monkeypatch, None, [], history=history)
    tomb = _doc(superseded_at=DELETED.replace(microsecond=0))
    later = EFFECTS + timedelta(days=7)
    await anchoring.revive(tomb, _doc(version=12), actor="human:ada", at=later)
    (wave,) = waves
    assert (wave.anchors, wave.parses) == ([], [])
    (t,) = wave.marks.transitions
    assert (t.before, t.after.mark_id, t.after.open) == (None, "s1", True)
    assert [(p["key"], p["closed_at"]) for p in t.after.parts] == [("e1", None)]


async def test_a_restore_revives_the_rests_on_edges_its_delete_ended(
    monkeypatch: pytest.MonkeyPatch, waves: list[WavePlan]
) -> None:
    """The record a restore revives names the document's decisions, and every build reads
    it as current, so none links them again: the edges the delete ended come back live,
    under the restored identity, with the decision mark. An edge ended before the delete
    stays ended; past the purge horizon the record is parsed again and no edge comes
    back, while the mark still opens."""
    rec = _record(EFFECTS) | {"repo_ids": [], "explicit_anchors": 0}
    by_delete = _closed(_decision_mark(), "document_deleted", EFFECTS)
    ended = _rests_on("d1", EFFECTS)
    dropped = _rests_on("d0", EFFECTS - timedelta(hours=1))  # a revision's, before the delete
    _held(monkeypatch, rec, [], history=[by_delete], edges=[ended, dropped])
    tomb = _doc(superseded_at=DELETED.replace(microsecond=0))
    restored = _doc(version=12, agent="w", user_id="ada")
    await anchoring.revive(tomb, restored, actor="human:ada", at=RESTORED_AT)
    (wave,) = waves
    (edge,) = wave.links
    assert (edge["edge_id"], edge["tombstoned_at"], edge["actor"]) == ("d1", None, "human:ada")
    assert (edge["agent"], edge["user_id"], edge["session_id"]) == ("w", "ada", "-")
    assert (edge["checked_at"], edge["target_revision"]) == (OPENED, 3)
    assert edge["version"] > ended["version"]
    (t,) = wave.marks.transitions
    assert (t.before, t.after.cause, t.after.open) == (None, "decision", True)

    waves.clear()
    _held(monkeypatch, None, [], history=[by_delete], edges=[ended])
    later = EFFECTS + timedelta(days=7)
    await anchoring.revive(tomb, restored, actor="human:ada", at=later)
    (wave,) = waves
    assert (wave.links, wave.parses) == ([], [])
    assert [t.after.mark_id for t in wave.marks.transitions] == ["m-decision"]


async def test_a_failed_carry_leaves_the_write_standing_counted_deferred(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`guarded` says whether the carry ran: a move ends the edges a deleted document left
    at the arrival only when it did."""
    counted: list[str] = []

    async def fails() -> None:
        raise RuntimeError("ClickHouse is down")

    async def carries() -> None:
        return None

    monkeypatch.setattr(
        document_effects,
        "record_document_anchoring",
        lambda *, outcome, **_: counted.append(outcome),
    )
    ctx = WriteContext(ORG, NS, URI, "knowledge.restore", "human:ada", None, _doc())
    assert await document_effects.guarded(fails(), ctx) is False
    assert counted == ["deferred"]
    assert await document_effects.guarded(carries(), ctx) is True
    assert counted == ["deferred"]
