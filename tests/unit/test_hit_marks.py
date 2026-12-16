"""What a page of knowledge hits says of its sections' code (`hit_marks.apply`): each
hit's code fields, note and use guidance, and stale hits moved below their fresh peers
by the memory rule.

A defect these fail on: a stale hit removed or left above an equally relevant fresh one,
a moved or labelled body change ranking a hit lower, a stale hit moved below a noise row
or an exact-key hit or a date-ordered page reordered, a failed marks read serving a hit
as fresh or not applicable, hit fields taken from a part other than the worst or from a
redacted part where a readable one is as bad, a replaced document's hit left above its
fresh peers, with no replacer or with guidance that calls it current, an agent's note
on a document a person protected telling it to fix the text with knowledge.upsert, or a
decision its reader cannot read named anywhere on its hit."""

from __future__ import annotations

import json
from dataclasses import replace
from typing import Any

import pytest

from server.knowledge.api.models_knowledge import DecisionChangeOut, _SearchHit
from server.knowledge.app import document_rules, hit_marks, marks_read
from server.knowledge.app.decision_mark_reads import DecisionPage
from server.knowledge.app.marks_read import DocumentMarks, PageMarks, ServedDocumentMarks
from server.knowledge.domain import marks
from server.knowledge.domain.decision_links import split_address
from server.knowledge.domain.document_review import NO_RULES, ReviewRules
from server.knowledge.domain.mark_notes import ServedReplacer
from server.knowledge.domain.marks import PartChange
from server.knowledge.domain.text_owner import LOOM_OWNER
from server.knowledge.store.document_marks import OpenRead
from server.knowledge.store.documents import PageDocument
from server.memory.app.decision_targets import ReaderView
from server.observability import degradations
from tests.unit._served_marks import (
    ANCHORED,
    D2,
    LATEST,
    S2_SCENARIO,
    SCENARIO,
    D,
    check,
    decision_change,
    mark,
    part,
    stored_decision_mark,
    unreadable,
)

ORG, NS = "acme", "docs"


@pytest.fixture(autouse=True)
def _names(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hit_marks, "repo_display_names", lambda _org: {"r1": "widgets"})


def _hit(uri: str, **over: Any) -> _SearchHit:
    fields: dict[str, Any] = {
        "source_uri": uri,
        "chunk_idx": 0,
        "content": f"text of {uri}",
        "tags": [],
        "distance": 0.2,
        "similarity": 0.8,
        "namespace": NS,
        "section_path": ["Auth"],
        "source_class": "asserted",
    }
    return _SearchHit(**(fields | over))


def _row(uri: str, namespace: str = NS, protected_by: str = "") -> PageDocument:
    return PageDocument(
        namespace=namespace,
        source_uri=uri,
        title="",
        source_link="",
        source_modified_at="",
        actor="human:dana",
        metadata="{}",
        version=1,
        content_sha256="sha",
        tags=[],
        format="",
        source_class="asserted",
        protected_by=protected_by,
    )


def _doc(uri: str, *marks: Any) -> ServedDocumentMarks:
    return ServedDocumentMarks((NS, uri), None, tuple(marks), (), {"r1": check()})


def _apply(
    hits: list[_SearchHit], *docs: ServedDocumentMarks, order: str = "relevance"
) -> list[str]:
    found = {(NS, h.source_uri): _row(h.source_uri) for h in hits}
    page = hit_marks.ServedPage({d.key: d for d in docs}, {"r1": "widgets"})
    return [h.source_uri for h in hit_marks.apply(hits, found, page, order=order)]


def test_stale_and_fresh_equal_match_fresh_first_both_served() -> None:
    stale, fresh = _hit("doc://stale"), _hit("doc://fresh")
    assert _apply([stale, fresh], _doc("doc://stale", mark())) == ["doc://fresh", "doc://stale"]
    assert stale.code_state == "changed" and stale.score == fresh.score  # scores are kept
    assert fresh.code_state == "" and fresh.stale_note == ""


@pytest.mark.parametrize(
    "held",
    [
        mark(part(state="moved", change_kind=""), demotes=False),
        mark(demotes=False, body_label=True),  # a body change its repository labels
    ],
    ids=["moved", "label"],
)
def test_moved_and_label_marks_do_not_demote(held: Any) -> None:
    order = _apply([_hit("doc://a"), _hit("doc://b")], _doc("doc://a", held))
    assert order == ["doc://a", "doc://b"]


def test_noise_rows_are_not_passed() -> None:
    hits = [_hit("doc://stale"), _hit("doc://noise", noise=True)]
    assert _apply(hits, _doc("doc://stale", mark())) == ["doc://stale", "doc://noise"]


def test_exact_key_hit_is_placed() -> None:
    hits = [_hit("doc://stale", keys_matched=["verifyToken"]), _hit("doc://fresh")]
    assert _apply(hits, _doc("doc://stale", mark())) == ["doc://stale", "doc://fresh"]


def test_recent_order_is_not_moved() -> None:
    hits = [_hit("doc://stale"), _hit("doc://fresh")]
    order = _apply(hits, _doc("doc://stale", mark()), order="recent")
    assert order == ["doc://stale", "doc://fresh"]
    assert hits[0].code_state == "changed"


async def test_marks_read_failure_serves_unknown_and_notes(monkeypatch: pytest.MonkeyPatch) -> None:
    async def fails(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("clickhouse is away")

    monkeypatch.setattr(marks_read, "marks_for", fails)
    degradations.begin()
    hits = [_hit("doc://a"), _hit("doc://b")]
    page = await hit_marks.read(ORG, hits, op="knowledge.search")
    assert page == hit_marks.ServedPage(None, {"r1": "widgets"})
    assert degradations.current() == ["knowledge.search: marks_unread (ConnectionError)"]
    found = {(NS, h.source_uri): _row(h.source_uri) for h in hits}
    served = hit_marks.apply(hits, found, page, order="relevance")
    assert [h.source_uri for h in served] == ["doc://a", "doc://b"]
    for h in served:
        assert h.use_guidance is not None and h.use_guidance.freshness.code == "unknown"
        assert (h.code_state, h.stale_note, h.text_owner) == ("unknown", "", LOOM_OWNER)


def test_hit_fields_follow_the_worst_part() -> None:
    moved = part(key="p2", state="moved", change_kind="", latest_commit="b" * 40)
    changed = part()
    hit = _hit("doc://a")
    _apply([hit], _doc("doc://a", mark(moved, changed)))
    assert hit.code_state == "changed"
    assert (hit.code_changed_since, hit.code_rev) == (LATEST, ANCHORED)
    assert [a.state for a in hit.stale_anchors] == ["moved", "changed"]
    assert [(link.symbol, link.was_symbol) for link in hit.code_moved] == [
        ("verifyToken", "validateToken"),
        ("verifyToken", "validateToken"),
    ]
    assert hit.use_guidance is not None and hit.use_guidance.next_step == "recheck_source"
    assert hit.stale_note.startswith(" (code_state=changed) (the code this section describes")


def test_a_readable_part_gives_the_commits_over_a_redacted_one_in_its_state() -> None:
    redacted = unreadable(part(key="p2", repo_id="r2"))
    hit = _hit("doc://a")
    _apply([hit], _doc("doc://a", mark(redacted, part())))
    assert (hit.code_changed_since, hit.code_rev) == (LATEST, ANCHORED)


def test_a_returned_part_reads_fresh_names_nothing_and_does_not_demote() -> None:
    back = mark(part(state="returned"), demotes=False)
    hit = _hit("doc://a")
    assert _apply([hit, _hit("doc://b")], _doc("doc://a", back)) == ["doc://a", "doc://b"]
    assert (hit.code_state, hit.code_changed_since, hit.stale_anchors) == ("fresh", "", [])
    assert "code is back" in hit.stale_note


def test_a_mirrored_hits_marks_are_its_stored_rows() -> None:
    hit = _hit("doc://copy")
    hit._stored_at = ("mirror-ns", "doc://stored")
    found = {("mirror-ns", "doc://stored"): _row("doc://stored", "mirror-ns")}
    doc = ServedDocumentMarks(("mirror-ns", "doc://stored"), None, (mark(),), (), {"r1": check()})
    hit_marks.apply([hit], found, hit_marks.ServedPage({doc.key: doc}, {}), order="relevance")
    assert hit.code_state == "changed"


def test_a_section_with_another_path_reads_its_document_level_only() -> None:
    doc_level = mark(replace(part(), state="missing"), section_key="", section="", section_path=())
    hit = _hit("doc://a", section_path=["Other"])
    _apply([hit], _doc("doc://a", mark(), doc_level))
    assert hit.code_state == "missing" and [a.state for a in hit.stale_anchors] == ["missing"]


def test_a_replaced_hit_names_its_replacer_ranks_lower_and_says_to_read_that_one() -> None:
    replacer = ServedReplacer(True, NS, "doc://new", "doc://new", "New")
    replaced = replace(_doc("doc://old"), replaced_by=replacer)
    old, fresh = _hit("doc://old"), _hit("doc://fresh")
    assert _apply([old, fresh], replaced) == ["doc://fresh", "doc://old"]
    assert old.replaced_by is not None and old.replaced_by.source_uri == "doc://new"
    assert old.stale_note == " (replaced by [doc://new] New: read that one instead)"
    assert old.use_guidance is not None and "document_replaced" in old.use_guidance.reasons
    assert fresh.replaced_by is None and fresh.stale_note == ""


def test_an_agents_note_on_a_protected_document_says_so_and_an_unmarked_hit_has_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(document_rules, "review_actor", lambda: "process:ci-bot")
    marked, plain = _hit("doc://marked"), _hit("doc://plain")
    found = {
        (NS, h.source_uri): _row(h.source_uri, protected_by="human:ada") for h in (marked, plain)
    }
    docs = (_doc("doc://marked", mark()), _doc("doc://plain"))
    page = hit_marks.ServedPage({d.key: d for d in docs}, {"r1": "widgets"})
    rules: dict[str, ReviewRules] = {NS: NO_RULES}
    hit_marks.apply([marked, plain], found, page, order="relevance", rules=rules)
    assert marked.stale_note.endswith("; protected: tell the user what should change)")
    assert (plain.code_state, plain.stale_note, plain.stale_anchors) == ("", "", [])


def _decided(uri: str, views: dict[Any, ReaderView], *changes: PartChange) -> ServedDocumentMarks:
    """The document at `uri` with an open decision mark of `changes`, served to a reader
    who may know of the decisions what `views` says."""
    m = stored_decision_mark(*changes, namespace=NS, source_uri=uri)
    read = OpenRead(
        m, marks.worst_state(m), marks.demotes(m, body_marks={}), marks.sorts_last(m, body_marks={})
    )
    page = PageMarks(
        org=ORG,
        docs={(NS, uri): DocumentMarks((NS, uri), None, (read,), ())},
        code_reads={},
        checks={},
        names={},
        decisions=DecisionPage(views),
    )
    return marks_read.served(page)[(NS, uri)]


READABLE = {
    split_address(D): ReaderView(True, scenario=SCENARIO, stage="decided"),
    split_address(D2): ReaderView(True, scenario=S2_SCENARIO, stage="decided"),
}


def test_decision_changes_and_freshness() -> None:
    """AC1: a hit resting on a superseded decision names it, its kind and its successor,
    says to recheck it, and ranks below a fresh peer."""
    stale, fresh = _hit("doc://stale"), _hit("doc://fresh")
    order = _apply([stale, fresh], _decided("doc://stale", READABLE))
    assert order == ["doc://fresh", "doc://stale"]
    assert stale.decision_changes == [
        DecisionChangeOut(key=D, kind="superseded", successor=D2, readable=True)
    ]
    assert stale.use_guidance is not None
    assert stale.use_guidance.freshness.decision == "changed"
    assert "decision_recheck_needed" in stale.use_guidance.reasons
    assert stale.use_guidance.next_step == "recheck_source"
    assert f'rests on "{SCENARIO}" ({D}), superseded on 2026-12-14 by "{S2_SCENARIO}"' in (
        stale.stale_note
    )
    assert fresh.decision_changes == [] and fresh.use_guidance is not None
    assert "decision" not in fresh.use_guidance.model_dump()["freshness"]


def test_worked_outcome_says_outcome_recorded_and_is_not_demoted() -> None:
    """AC9: an outcome recorded as working leaves the hit in place and asks no recheck."""
    worked = decision_change(state="revised", change_kind="outcome_recorded", successor="")
    worked = replace(worked, worked=True)
    hit, peer = _hit("doc://worked"), _hit("doc://peer")
    assert _apply([hit, peer], _decided("doc://worked", READABLE, worked)) == [
        "doc://worked",
        "doc://peer",
    ]
    assert hit.use_guidance is not None
    assert hit.use_guidance.freshness.decision == "outcome_recorded"
    assert "decision_recheck_needed" not in hit.use_guidance.reasons
    assert hit.decision_changes[0].kind == "outcome_recorded"
    assert "was recorded as working on 2026-12-14" in hit.stale_note


def test_unreadable_change_serves_no_key_anywhere() -> None:
    """AC3, N2.6: a reader who cannot read the decision is told one changed, and no field
    of the hit names its key, its scenario or the kind of its change: not even an outcome
    recorded as working, which its freshness reads as `changed`."""
    views = {r: ReaderView(False) for r in READABLE}
    worked = decision_change(state="revised", change_kind="outcome_recorded", successor="")
    for change in (decision_change(), replace(worked, worked=True)):
        hit = _hit("doc://hidden")
        _apply([hit], _decided("doc://hidden", views, change))
        wire = json.dumps(hit.model_dump(mode="json"))
        for secret in ("decision:", SCENARIO, S2_SCENARIO, "superseded", "outcome_recorded"):
            assert secret not in wire, secret
        assert hit.decision_changes == [DecisionChangeOut(readable=False)]
        assert hit.decision_changes[0].kind == ""
        assert "a decision this document rests on changed" in hit.stale_note
        assert hit.use_guidance is not None and hit.use_guidance.freshness.decision == "changed"
