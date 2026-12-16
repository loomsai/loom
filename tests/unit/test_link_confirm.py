"""The built-from half of a confirm: a page's source parts close once their reader names
the revision each source is at now, and nothing is written when one has moved on.

A defect these fail on: a part looked up before the caller's read permission of its
source is checked (the answer tells whether the page was built from a document they
cannot read); a grant that could not be read answered with the final 403; a confirm
over an older revision that clears a part; a deleted source confirmed without its last
revision; a `mark_id` that clears a part still naming a source; a confirmed edge that
keeps the revision it was built from, so the next pass raises it again; a source entry
answered `cleared` beside a code entry that conflicts."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.core.errors import AuthInsufficientError, BackendUnavailableError, ValidationError
from server.knowledge.api.models_anchors import SeenSource
from server.knowledge.app import link_confirm, link_targets, marks_confirm
from server.knowledge.app.link_confirm import SourceEntry
from server.knowledge.app.mark_writes import WavePlan
from server.knowledge.app.marks_confirm import ConfirmEntry
from server.knowledge.domain import document_links as rules
from server.knowledge.domain import marks
from server.knowledge.domain.document_links import TargetHead
from server.knowledge.domain.marks import Close, Mark, PartChange
from server.knowledge.domain.sections import DOCUMENT_KEY, keyed
from server.knowledge.store import document_links
from server.knowledge.store.document_links import LinkRow
from server.knowledge.store.documents import DocumentRow

ORG, NS, PAGE = "acme", "docs", "kb/summary.md"
A, B = "kb/a.md", "kb/b.md"
AT = datetime(2026, 12, 1, 9, 0)
CLOSE = Close(how="confirmed", by="human:ada", by_kind="person", channel="", at=AT)


def _doc() -> DocumentRow:
    return DocumentRow(
        org=ORG,
        namespace=NS,
        source_uri=PAGE,
        doc_id="d1",
        content="# Summary\n",
        version=3,
        ingested_at=AT,
    )


def _edge(edge_id: str, uri: str, **over: Any) -> LinkRow:
    fields: dict[str, Any] = {
        "org": ORG,
        "namespace": NS,
        "source_uri": PAGE,
        "kind": "derived_from",
        "edge_id": edge_id,
        "target_namespace": NS,
        "target_uri": uri,
        "target_key": rules.target_key(ORG, NS, uri),
        "target_revision": 3,
        "target_sha256": "h3",
        "state": "revised",
        "target_revision_now": 4,
    }
    return document_links.link_row(**(fields | over))


def _mark(*edges: LinkRow, heads: dict[str, TargetHead | None]) -> Mark:
    changes = []
    for e in edges:
        o = rules.observe(_live(e), heads[e["edge_id"]])
        assert o.part is not None
        changes.append(o.part)
    out = marks.raise_parts(
        None,
        changes,
        namespace=NS,
        source_uri=PAGE,
        cause="source",
        section_key=DOCUMENT_KEY,
        section_path=(),
        section_sha256="",
        at=AT,
        mark_id="m1",
    )
    assert out is not None
    return out


def _live(e: LinkRow) -> rules.EdgeFacts:
    """The edge as it was before its source changed: live at the revision it names."""
    return replace(document_links.facts(e), state="live", target_revision_now=3)


class _World:
    def __init__(self, edges: list[LinkRow], heads: dict[str, TargetHead]) -> None:
        self.edges = edges
        self.heads = {(NS, uri): h for uri, h in heads.items()}
        self.unreadable: set[tuple[str, str]] = set()
        self.reads: list[str] = []

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        async def readable(
            org: str, targets: Any, *, verified: bool = False
        ) -> set[tuple[str, str]]:
            self.reads.append("readable")
            return set(targets) - self.unreadable

        async def of_documents(org: str, docs: Any) -> list[LinkRow]:
            self.reads.append("edges")
            return list(self.edges)

        async def heads(org: str, targets: Any) -> dict[tuple[str, str], TargetHead]:
            return {t: self.heads[t] for t in targets if t in self.heads}

        monkeypatch.setattr(link_targets, "readable", readable)
        monkeypatch.setattr(link_targets, "heads", heads)
        monkeypatch.setattr(document_links, "of_documents", of_documents)


def _seen(index: int, uri: str, revision: int, *, deleted: bool = False) -> SourceEntry:
    seen = SeenSource(source_uri=uri, revision=revision, deleted=deleted)
    return SourceEntry(index=index, section="", seen=seen, mark_id="")


def _by_mark(index: int, mark_id: str = "m1") -> SourceEntry:
    return SourceEntry(index=index, section="", seen=None, mark_id=mark_id)


async def _confirm(mark: Mark | None, *entries: SourceEntry) -> link_confirm.SourceConfirm:
    return await link_confirm.confirm_sources(_doc(), entries, mark, close=CLOSE)


@pytest.mark.asyncio
async def test_a_source_the_caller_cannot_read_is_refused_before_any_part_is_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _World([_edge("e1", A)], {A: TargetHead(4, "h4", "-", False)})
    w.unreadable = {(NS, A), (NS, "kb/never-linked.md")}
    w.install(monkeypatch)
    for uri in (A, "kb/never-linked.md"):
        with pytest.raises(AuthInsufficientError) as caught:
            await _confirm(None, _seen(0, uri, 4))
        assert caught.value.extra["reason"] == "cannot_read_change"
        assert uri not in caught.value.message
    assert w.reads == ["readable", "readable"]


@pytest.mark.asyncio
async def test_a_grant_that_could_not_be_read_is_a_retry_and_reads_no_part(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    edges = AsyncMock(return_value=[_edge("e1", A)])
    monkeypatch.setattr(link_targets, "row_reach", AsyncMock(return_value=None))
    monkeypatch.setattr(document_links, "of_documents", edges)
    with pytest.raises(BackendUnavailableError):
        await _confirm(None, _seen(0, A, 4))
    edges.assert_not_awaited()


@pytest.mark.asyncio
async def test_the_live_revision_clears_the_part_and_re_anchors_its_edge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    edge, head = _edge("e1", A), TargetHead(4, "h4", "ada", False)
    _World([edge], {A: head}).install(monkeypatch)
    mark = _mark(edge, heads={"e1": head})
    out = await _confirm(mark, _seen(0, A, 4))
    assert [(r.result, r.mark_id) for r in out.results] == [("cleared", "m1")]
    assert out.change is not None and out.change[1].closed_at is not None
    (row,) = out.reread
    assert (row["target_revision"], row["target_sha256"], row["state"]) == (4, "h4", "live")
    assert (row["target_revision_now"], row["target_user_id"], row["actor"]) == (
        4,
        "ada",
        "human:ada",
    )
    assert row["version"] > edge["version"]


@pytest.mark.asyncio
async def test_an_older_revision_is_a_conflict_and_clears_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a, b = _edge("e1", A), _edge("e2", B)
    head = TargetHead(4, "h4", "-", False)
    _World([a, b], {A: head, B: head}).install(monkeypatch)
    mark = _mark(a, b, heads={"e1": head, "e2": head})
    out = await _confirm(mark, _seen(0, A, 4), _seen(1, B, 3))
    assert [(r.index, r.result) for r in out.results] == [(0, "cleared"), (1, "conflict")]
    assert (out.results[1].revision_now, out.results[1].deleted) == (4, False)
    assert out.change is None and out.reread == []
    assert B in out.moved_on[1] and "4" in out.moved_on[1]


@pytest.mark.asyncio
async def test_a_deleted_source_confirms_only_at_its_last_revision_marked_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    edge = _edge("e1", A, state="deleted")
    head = TargetHead(5, "h5", "-", True)
    _World([edge], {A: head}).install(monkeypatch)
    mark = _mark(edge, heads={"e1": head})
    conflict = await _confirm(mark, _seen(0, A, 5))
    assert (conflict.results[0].result, conflict.results[0].deleted) == ("conflict", True)
    out = await _confirm(mark, _seen(0, A, 5, deleted=True))
    assert out.results[0].result == "cleared"
    assert out.change is not None and out.reread == []


@pytest.mark.asyncio
async def test_a_mark_id_is_refused_while_a_part_still_names_a_source(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    edge, head = _edge("e1", A), TargetHead(4, "h4", "-", False)
    _World([edge], {A: head}).install(monkeypatch)
    mark = _mark(edge, heads={"e1": head})
    with pytest.raises(ValidationError) as caught:
        await _confirm(mark, _by_mark(0))
    assert caught.value.extra["reason"] == "mark_names_sources"


@pytest.mark.asyncio
async def test_a_mark_id_after_seen_sources_closing_every_named_part_clears_the_mark(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a = _edge("e1", A)
    gone = _edge("e2", B)
    head = TargetHead(4, "h4", "-", False)
    mark = _mark(a, gone, heads={"e1": head, "e2": None})
    scrubbed = document_links.link_row(gone, target_key=0, target_uri="", target_namespace="")
    _World([a, scrubbed], {A: head}).install(monkeypatch)
    out = await _confirm(mark, _by_mark(0), _seen(1, A, 4))
    assert [(r.index, r.result) for r in out.results] == [(0, "cleared"), (1, "cleared")]
    assert out.change is not None
    assert out.change[1].closed_at is not None
    assert not marks.open_parts(out.change[1])


@pytest.mark.asyncio
async def test_a_returned_part_confirms_at_the_revision_now(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    edge = _edge("e1", A, state="live", target_revision_now=5)
    head = TargetHead(5, "h3", "-", False)
    revised = rules.observe(_live(edge), TargetHead(4, "h4", "-", False)).part
    returned = rules.observe(
        replace(_live(edge), state="revised", target_revision_now=4), head
    ).part
    assert revised is not None and returned is not None and returned.state == "returned"
    opened = marks.raise_parts(
        None,
        [revised],
        namespace=NS,
        source_uri=PAGE,
        cause="source",
        section_key=DOCUMENT_KEY,
        section_path=(),
        section_sha256="",
        at=AT,
        mark_id="m1",
    )
    mark = marks.raise_parts(
        opened,
        [returned],
        namespace=NS,
        source_uri=PAGE,
        cause="source",
        section_key=DOCUMENT_KEY,
        section_path=(),
        section_sha256="",
        at=AT,
        mark_id="m1",
    )
    assert mark is not None
    assert [(p["state"], p["revision_now"]) for p in mark.parts] == [("returned", 5)]
    _World([edge], {A: head}).install(monkeypatch)
    out = await _confirm(mark, _seen(0, A, 5))
    assert out.results[0].result == "cleared" and out.change is not None


@pytest.mark.asyncio
async def test_a_section_entry_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    _World([], {}).install(monkeypatch)
    entry = SourceEntry(index=2, section="s1", seen=None, mark_id="m1")
    with pytest.raises(ValidationError) as caught:
        await _confirm(None, entry)
    assert caught.value.extra == {"reason": "section_not_document", "index": 2}


@pytest.mark.asyncio
async def test_a_source_the_page_has_no_open_part_for_is_not_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _World([_edge("e1", A, state="live")], {A: TargetHead(3, "h3", "-", False)}).install(
        monkeypatch
    )
    out = await _confirm(None, _seen(0, A, 3), _by_mark(1, "m9"))
    assert [r.result for r in out.results] == ["not_open", "not_open"]
    assert out.change is None


@pytest.mark.asyncio
async def test_a_source_entry_beside_a_conflicting_code_entry_is_skipped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A confirm is all or nothing: a code entry over a newer change of its section's code
    conflicts, so the source entry that would have cleared answers `skipped`, and nothing
    of the call is written."""
    edge, head = _edge("e1", A), TargetHead(4, "h4", "-", False)
    _World([edge], {A: head}).install(monkeypatch)
    (summary,) = keyed(PAGE, _doc().content, [])
    latest = "a1b2c3d4e5f6" + "f" * 28
    change = PartChange(
        key="k1",
        kind="symbol",
        channel="inline",
        declared="src/verify.py#verify",
        state="changed",
        change_kind="body",
        commit=latest,
        author="ada",
        place=None,
        was=None,
        code_namespace="widgets",
    )
    code = marks.raise_parts(
        None,
        [change],
        namespace=NS,
        source_uri=PAGE,
        cause="code",
        section_key=summary.key,
        section_path=summary.path,
        section_sha256=summary.text_hash,
        at=AT,
        mark_id="m2",
    )
    assert code is not None
    held = [code, _mark(edge, heads={"e1": head})]
    written: list[WavePlan] = []

    async def no_record(*_a: Any, **_k: Any) -> dict[str, Any]:
        return {}

    async def open_of(org: str, docs: Any) -> dict[tuple[str, str], list[Mark]]:
        return {(NS, PAGE): held}

    async def reads(*_a: Any, **_k: Any) -> bool:
        return True

    async def wave(plan: WavePlan, **_k: Any) -> None:
        written.append(plan)

    monkeypatch.setattr(marks_confirm.document_parses, "records", no_record)
    monkeypatch.setattr(marks_confirm.document_marks, "open_of_documents", open_of)
    monkeypatch.setattr(marks_confirm, "row_reach", reads)
    monkeypatch.setattr(marks_confirm, "write_wave", wave)
    plan = await marks_confirm.plan_confirm(
        _doc(),
        [
            ConfirmEntry(0, "Summary", "0123456789ab"),
            ConfirmEntry(1, "", "", SeenSource(source_uri=A, revision=4)),
        ],
        note="",
        actor="human:ada",
        channel="http",
        at=AT,
    )
    await marks_confirm.apply(plan)
    assert [(r.index, r.mark_id, r.result) for r in plan.results] == [
        (0, "m2", "conflict"),
        (1, "m1", "skipped"),
    ]
    assert plan.conflict and not plan.marks and plan.links == [] and written == []
    assert sorted(m.mark_id for m in plan.still_open) == ["m1", "m2"]
