"""What a page of documents' marks reads as to its reader (`marks_read.served`) and what
one hit's section, or a section named by its key, reads as (`section_view`,
`section_view_by_key`), from what `marks_for` read; no statement runs.

A defect these fail on: a code detail (place, name, line, commit, author, check commit,
lag, error) of a repository the caller cannot read served to them, a stored repository
id printed as a name, a default repository labelled by a stored text that is no name the
code registry holds for it, a check view of a repository only the document's scope names, a
hit on a duplicate heading or below an empty-bodied heading that misses its section's
mark, a section named by its key that reads a sibling's or the preamble's mark, a
section that reads fresh while its repository is not checked, or a `replaced` close
whose history names no replacer, or names one its reader cannot read."""

from __future__ import annotations

import asyncio
import functools
import hashlib
import inspect
import json
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import asdict
from datetime import datetime
from typing import Any

import pytest

from server.code.app.repo_scope import Repository
from server.knowledge.api.models_knowledge import _SearchHit
from server.knowledge.app import document_reads, hit_marks, list_living, marks_read
from server.knowledge.app.decision_mark_reads import DecisionPage, RestsOnRead, page_decisions
from server.knowledge.app.links_read import NO_LINKS, PageLinks, ServedLinks
from server.knowledge.app.marks_read import (
    AnchorView,
    DocumentMarks,
    PageMarks,
    SectionIndex,
    ServedDocumentMarks,
)
from server.knowledge.domain import hidden_text, mark_notes, marks, sections
from server.knowledge.domain.anchor_check import CheckState
from server.knowledge.domain.decision_links import split_address
from server.knowledge.domain.hidden_text import Part
from server.knowledge.domain.mark_notes import ServedReplacer
from server.knowledge.domain.marks import Mark, PartChange
from server.knowledge.domain.text_owner import TextOwner
from server.knowledge.store.document_marks import OpenRead
from server.memory.app import decision_targets
from server.memory.app.decision_targets import ReaderView
from server.observability import degradations
from tests.unit import code_registry_fake
from tests.unit._served_marks import D, stored_decision_mark

AT = datetime(2026, 12, 1, 9, 0)
NS, URI = "docs", "doc://auth.md"
KEY = (NS, URI)
TEXT = (
    "# Guide\n## Auth\n\nBody of auth\n\n## Notes\n\nfirst\n\n## Notes\n\nsecond\n\n"
    "# Billing\n\nbill\n"
)
SECTIONS = sections.keyed(URI, TEXT, [])
GUIDE, AUTH, NOTES1, NOTES2, BILLING = (s.key for s in SECTIONS)
LIVE = "live-sha"
ANCHORED = "3f9c0a1b2c4d" + "e" * 28
LATEST = "a1b2c3d4e5f6" + "f" * 28
CHECKED = "0123456789ab" + "c" * 28
AUTHOR = "Ada Lovelace"
SECRETS = ("verifyToken", "src/auth", LATEST[:12], ANCHORED[:12], AUTHOR)
# The code registry's one repository: a namespace's default.
PAYMENTS = code_registry_fake.entry(
    "payments-svc", "acme/payments", "https://git.example/acme/payments.git"
)
PAYMENTS_ID = code_registry_fake.repo_id(PAYMENTS)


def _index(
    repo_ids: tuple[str, ...] = ("r1",),
    *,
    via: str = "frontmatter",
    ref: str = "acme/widgets",
    sha: str = LIVE,
    secs: tuple[sections.DocSection, ...] = tuple(SECTIONS),
) -> SectionIndex:
    return SectionIndex.of(
        {
            "content_sha256": sha,
            "doc_version": 3,
            "repo_ids": list(repo_ids),
            "scope_via": via,
            "scope_ref": ref,
            "sections": sections.to_record(secs),
        }
    )


def _change(key: str = "p1", *, repo: str = "r1", cns: str = "widgets", **over: Any) -> PartChange:
    fields: dict[str, Any] = {
        "key": key,
        "kind": "symbol",
        "channel": "inline",
        "declared": "#validateToken",
        "state": "changed",
        "change_kind": "body",
        "commit": LATEST,
        "author": AUTHOR,
        "place": {
            "path": "src/auth/verify.ts",
            "name": "verifyToken",
            "start_line": 12,
            "end_line": 40,
        },
        "was": {
            "path": "src/auth/validate.ts",
            "name": "validateToken",
            "start_line": 3,
            "end_line": 30,
        },
        "anchored_commit": ANCHORED,
        "repo_id": repo,
        "code_namespace": cns,
    }
    return PartChange(**(fields | over))


def _mark(
    section_key: str = AUTH,
    path: tuple[str, ...] = ("Guide", "Auth"),
    *changes: PartChange,
    mark_id: str = "m1",
) -> Mark:
    out = marks.raise_parts(
        None,
        list(changes) or [_change()],
        namespace=NS,
        source_uri=URI,
        cause="code",
        section_key=section_key,
        section_path=path,
        section_sha256="h",
        at=AT,
        mark_id=mark_id,
    )
    assert out is not None
    return out


def _read(m: Mark) -> OpenRead:
    body = {}
    return OpenRead(
        m,
        marks.worst_state(m),
        marks.demotes(m, body_marks=body),
        marks.sorts_last(m, body_marks=body),
    )


def _check(repo: str = "r1", cns: str = "widgets", **over: Any) -> CheckState:
    fields: dict[str, Any] = {"state": "checked", "checked_commit": CHECKED, "lag_s": 90}
    return CheckState(repo_id=repo, code_namespace=cns, **(fields | over))


def _page(
    *reads: Mark,
    index: SectionIndex | None = None,
    reads_code: dict[str, bool] | None = None,
    checks: dict[str, CheckState] | None = None,
    tracking: tuple[AnchorView, ...] = (),
    names: dict[str, str] | None = None,
) -> ServedDocumentMarks:
    page = PageMarks(
        org="acme",
        docs={KEY: DocumentMarks(KEY, index, tuple(_read(m) for m in reads), tracking)},
        code_reads={"widgets": True} if reads_code is None else reads_code,
        checks={"r1": _check()} if checks is None else checks,
        names={"r1": "widgets", "r2": "payments"} if names is None else names,
    )
    return marks_read.served(page)[KEY]


def _wire(doc: ServedDocumentMarks) -> str:
    owner = TextOwner(kind="loom")
    outs = marks_read.mark_outs(doc, owner=owner, mode="publish")
    return json.dumps([o.model_dump(mode="json") for o in outs])


def test_readers_get_places_commits_authors() -> None:
    doc = _page(_mark(), index=_index())
    (m,) = doc.marks
    (p,) = m.parts
    assert (m.change_readable, m.first_commit, m.latest_commit) == (True, LATEST, LATEST)
    assert m.latest_commit_author == AUTHOR and m.repo_labels == ("widgets",)
    assert p.place == mark_notes.ServedPlace("src/auth/verify.ts", "verifyToken", 12, 40)
    assert (p.anchored_commit, p.latest_author, p.code_namespace) == (ANCHORED, AUTHOR, "widgets")
    assert doc.checks["r1"].checked_commit == CHECKED and doc.checks["r1"].lag_s == 90
    assert m.section == "Auth"  # its title: no other heading has it


def test_served_redacts_every_code_detail_for_non_readers() -> None:
    checks = {"r1": _check(error="git fetch timed out", state="failing")}
    doc = _page(_mark(), index=_index(), reads_code={"widgets": False}, checks=checks)
    (m,) = doc.marks
    (p,) = m.parts
    assert not m.change_readable and not p.change_readable
    assert (m.first_commit, m.latest_commit, m.latest_commit_author) == ("", "", "")
    assert (p.anchored_commit, p.first_commit, p.latest_commit, p.latest_author) == ("",) * 4
    assert (p.place, p.was, p.code_namespace) == (None, None, "")
    view = doc.checks["r1"]
    assert (view.checked_commit, view.lag_s, view.error, view.readable) == ("", 0, "", False)
    assert view.state == "failing" and view.repo_label == "acme/widgets"
    wire = _wire(doc)
    for secret in SECRETS:
        assert secret not in wire, secret
    assert "Only someone who can read acme/widgets can check this" in wire


def test_served_redacts_each_part_by_its_repository() -> None:
    both = _mark(AUTH, ("Guide", "Auth"), _change("p1"), _change("p2", repo="r2", cns="payments"))
    doc = _page(both, index=_index(("r1", "r2")), reads_code={"widgets": True, "payments": False})
    (m,) = doc.marks
    mine, theirs = m.parts
    assert mine.change_readable and mine.place is not None and mine.latest_commit == LATEST
    assert not theirs.change_readable and theirs.place is None and theirs.latest_commit == ""
    assert not m.change_readable and (m.first_commit, m.latest_commit) == ("", "")
    assert m.repo_labels == ("widgets", "acme/widgets")


def test_a_missing_code_read_fails_closed() -> None:
    (m,) = _page(_mark(), index=_index(), reads_code={}).marks
    assert not m.change_readable and m.parts[0].place is None


def test_a_decision_part_is_served_unreadable() -> None:
    """Fails when a decision part the page read no view of reads as readable through a
    code read of its empty code namespace: a confirm line would then send no
    `--seen-decision`, which the CLI refuses."""
    change = _change(
        "team-arch/decision:" + "a" * 16,
        kind="decision",
        channel="frontmatter",
        declared="",
        state="revised",
        change_kind="revised",
        commit="",
        author="",
        place=None,
        was=None,
        anchored_commit="",
        repo="",
        cns="",
    )
    m = marks.raise_parts(
        None,
        [change],
        namespace=NS,
        source_uri=URI,
        cause="decision",
        section_key=sections.DOCUMENT_KEY,
        section_path=(),
        section_sha256="",
        at=AT,
        mark_id="m-decision",
    )
    assert m is not None
    (served,) = _page(m, index=_index(), reads_code={"": True}).marks
    (p,) = served.parts
    assert not served.change_readable and not p.change_readable
    assert (p.change_kind, p.code_namespace, p.place) == ("", "", None)


def _decided_page(m: Mark, decisions: DecisionPage) -> ServedDocumentMarks:
    key = (m.namespace, m.source_uri)
    page = PageMarks(
        org="acme",
        docs={key: DocumentMarks(key, None, (_read(m),), ())},
        code_reads={},
        checks={},
        names={},
        decisions=decisions,
    )
    return marks_read.served(page)[key]


def test_hidden_part_key_is_stable_and_opaque() -> None:
    """A decision part its reader cannot read is served under a key that names nothing,
    the same at every read and another in another mark, and that a reader holding the
    mark id and the document's `decisions:` keys cannot recompute."""
    views = {split_address(D): ReaderView(False)}
    first, again = (_decided_page(stored_decision_mark(), DecisionPage(views)) for _ in "ab")
    (p,), (q,) = first.marks[0].parts, again.marks[0].parts
    assert p.key == q.key and p.key.startswith("hidden:") and len(p.key) == 23
    assert "3f9a0c2e7b1d4a55" not in p.key and p.decision == mark_notes.UNREADABLE_DECISION
    guessed = hashlib.sha256(f"m-decision\0{D}".encode()).hexdigest()[:16]
    assert p.key != f"hidden:{guessed}"
    other = _decided_page(stored_decision_mark(mark_id="m-other"), DecisionPage(views))
    assert other.marks[0].parts[0].key != p.key
    readable = {split_address(D): ReaderView(True, scenario="Retry delay")}
    (shown,) = _decided_page(stored_decision_mark(), DecisionPage(readable)).marks[0].parts
    assert shown.key == D and shown.decision is not None and shown.decision.readable


async def test_failed_decision_read_degrades(monkeypatch: Any) -> None:
    """A failed decision read is noted and serves every part unread: no kind, the hit line
    and the check note saying to try again, never to ask a steward."""

    async def fails(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("clickhouse is away")

    _install_reads(monkeypatch)
    decided = stored_decision_mark(namespace=NS, source_uri=URI)
    monkeypatch.setattr(marks_read.document_marks, "open_reads", _answer({KEY: [_read(decided)]}))
    monkeypatch.setattr(marks_read.decision_mark_reads, "page_decisions", page_decisions)
    monkeypatch.setattr(decision_targets, "reader_view", fails)
    degradations.begin()
    page = await marks_read.marks_for("acme", [KEY])
    assert degradations.current() == ["knowledge: decisions_unread (ConnectionError)"]
    (m,) = marks_read.served(page)[KEY].marks
    (p,) = m.parts
    assert p.decision == mark_notes.UNREAD_DECISION and p.key.startswith("hidden:")
    out = marks_read.part_out(p)
    assert out.decision is not None
    assert (out.decision.unread, out.decision.readable, out.decision.change_kind) == (
        True,
        False,
        "",
    )
    owner = TextOwner(kind="loom")
    hit = mark_notes.hit_note([m], [], owner=owner, mode="publish", draft_clears=False)
    assert hit == mark_notes.TEMPLATES["hit.decision_unread"]
    assert mark_notes.cannot_check_note(m) == mark_notes.TEMPLATES["cannot_check.decision_unread"]


def _answer(value: Any) -> Any:
    async def run(*_a: Any, **_k: Any) -> Any:
        return value

    return run


def _default(ref: str) -> SectionIndex:
    """The record of a document under its namespace's default repository, `PAYMENTS`."""
    return _index((PAYMENTS_ID,), via="default", ref=ref)


def _label(org: str, index: SectionIndex | None, repo_id: str) -> str:
    """`declared_label` over the module's `shown_reference`, as `served` asks it."""
    return marks_read.declared_label(org, index, repo_id, marks_read.shown_reference)


def test_declared_label_names_the_default_by_a_name_of_the_registry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    code_registry_fake.configure(monkeypatch, PAYMENTS)
    label = _label
    assert label("acme", _default("payments-svc"), PAYMENTS_ID) == "payments-svc"
    assert label("acme", _default("git.example/acme/payments"), PAYMENTS_ID) == (
        "git.example/acme/payments"
    )
    assert label("acme", _default(""), PAYMENTS_ID) == mark_notes.DEFAULT_REPOSITORY
    assert label("acme", _index(via="tag", ref=""), "r1") == "repo:r1"
    assert label("acme", _index(via="frontmatter", ref="acme/widgets"), "r1") == "acme/widgets"


def test_a_default_label_is_a_name_the_registry_holds_for_the_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a default record's `scope_ref` is printed as stored: a record can hold
    a text that is no name of the registry, and a caller who cannot read the repository
    is shown the label."""
    code_registry_fake.configure(monkeypatch, PAYMENTS)
    label = _label
    default = mark_notes.DEFAULT_REPOSITORY
    for stored in ("ci/made-up@git.example/acme", "ci/tok/en", "git.example/acme/other"):
        assert label("acme", _default(stored), PAYMENTS_ID) == default
    assert label("acme", _default("made-up@git.example/acme/payments"), PAYMENTS_ID) == (
        "acme/payments"
    )
    # in another org the registry holds no such repository
    assert label("other", _default("payments-svc"), PAYMENTS_ID) == default
    change = _change(repo=PAYMENTS_ID, cns="payments-svc")
    hidden = _page(
        _mark(AUTH, ("Guide", "Auth"), change),
        index=_default("ci/made-up@git.example/acme"),
        reads_code={"payments-svc": False},
        checks={PAYMENTS_ID: _check(PAYMENTS_ID, "payments-svc")},
        names={PAYMENTS_ID: "payments-svc"},
    )
    assert hidden.marks[0].repo_labels == (default,)
    assert hidden.checks[PAYMENTS_ID].repo_label == default
    assert "made" not in _wire(hidden)
    # an unread registry names nothing
    code_registry_fake.unread(monkeypatch)
    assert label("acme", _default("payments-svc"), PAYMENTS_ID) == default


def test_a_page_asks_the_registry_once_for_each_distinct_default_reference(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when `served` scans the registry once a mark or a document, or derives it
    more than once a page. Counted: the calls of `shown_reference`, and the derivations
    of the registry, which are the reads of its entries outside a `derived_once` block
    and the blocks that hold one."""
    registry = code_registry_fake.configure(monkeypatch, PAYMENTS)
    asked: list[tuple[str, str]] = []
    shown = marks_read.shown_reference

    def counted(org: str, repo_id: str, ref: str) -> str:
        asked.append((repo_id, ref))
        return shown(org, repo_id, ref)

    monkeypatch.setattr(marks_read, "shown_reference", counted)
    change = _change(repo=PAYMENTS_ID, cns="payments-svc")
    docs = {}
    for i in range(6):
        key = (NS, f"doc://{i}.md")
        reads = (_read(_mark(AUTH, ("Guide", "Auth"), change)), _read(_mark(mark_id="m2")))
        index = _default("payments-svc" if i % 2 else "acme/payments")
        docs[key] = DocumentMarks(key, index, reads, ())
    page = PageMarks(
        org="acme",
        docs=docs,
        code_reads={"payments-svc": False},
        checks={PAYMENTS_ID: _check(PAYMENTS_ID, "payments-svc")},
        names={PAYMENTS_ID: "payments-svc"},
    )
    served = marks_read.served(page)
    assert [d.marks[0].repo_labels for d in served.values()] == [
        ("acme/payments",),
        ("payments-svc",),
    ] * 3
    assert sorted(asked) == [(PAYMENTS_ID, "acme/payments"), (PAYMENTS_ID, "payments-svc")]
    assert registry.count == 1


def test_declared_label_never_prints_a_stored_id() -> None:
    label = functools.partial(_label, "acme")
    unreadable = mark_notes.UNREADABLE_REPOSITORY
    assert label(None, "r1") == unreadable  # no record
    assert label(_index(("r2",)), "r1") == unreadable  # a repository the record does not name
    assert label(_index(via="trunk", ref=""), "r1") == unreadable
    assert label(_index(via="frontmatter", ref=""), "r1") == unreadable
    # a mark on a document with no record names no id either
    doc = _page(_mark(), index=None, reads_code={"widgets": False})
    assert doc.marks[0].repo_labels == (unreadable,)


def test_repo_labels_are_display_names_for_readers_and_declared_references_otherwise() -> None:
    assert _page(_mark(), index=_index()).marks[0].repo_labels == ("widgets",)
    hidden = _page(_mark(), index=_index(via="tag"), reads_code={"widgets": False})
    assert hidden.marks[0].repo_labels == ("repo:r1",)


def test_non_reader_check_views_only_for_marked_or_tracked_repositories() -> None:
    checks = {
        "r1": _check(),
        "r2": _check("r2", "payments", state="not_checked", reason="no_mirror"),
        "r9": _check("r9", "secret"),
    }
    reads = {"widgets": True, "payments": False, "secret": False}
    scope = _index(("r1", "r2", "r9"))
    # only the scope names r2 and r9: neither is served to a caller who cannot read them
    assert set(_page(index=scope, reads_code=reads, checks=checks).checks) == {"r1"}
    marked = _mark(AUTH, ("Guide", "Auth"), _change("p2", repo="r2", cns="payments"))
    doc = _page(marked, index=scope, reads_code=reads, checks=checks)
    assert set(doc.checks) == {"r1", "r2"}
    view = doc.checks["r2"]
    assert (view.state, view.reason, view.checked_commit, view.readable) == (
        "not_checked",
        "no_mirror",
        "",
        False,
    )
    tracked = AnchorView(NOTES1, ("Guide", "Notes"), ("r9",), ("secret",))
    assert "r9" in _page(index=scope, reads_code=reads, checks=checks, tracking=(tracked,)).checks


def test_section_lines_count_heading_lines() -> None:
    lines = marks_read.section_lines(TEXT, _index())
    assert lines == {GUIDE: 1, AUTH: 2, NOTES1: 6, NOTES2: 10, BILLING: 14}
    for key, line in lines.items():
        assert TEXT.splitlines()[line - 1].startswith("#"), key


def test_section_lines_start_a_setext_heading_at_its_title() -> None:
    """Fails when a setext heading's line is its underline's: `line` names the heading's
    first line."""
    text = "---\ntitle: x\n---\n\nTitle\n=====\n\nIntro.\n\nNext\n----\n\nMore.\n"
    keyed = sections.keyed(URI, text, [])
    index = SectionIndex.of(
        {
            "content_sha256": LIVE,
            "doc_version": 3,
            "repo_ids": [],
            "scope_via": "none",
            "scope_ref": "",
            "sections": sections.to_record(keyed),
        }
    )
    lines = marks_read.section_lines(text, index)
    assert [lines[s.key] for s in keyed] == [5, 10]


def test_section_lines_count_the_text_served_without_hidden_passages() -> None:
    """Fails when a heading after a hidden passage is numbered in the stored text, not in
    the text `knowledge.get` serves. The first passage's cut takes the separator after
    it and ends at the heading; the second's takes the one before it."""
    r = hidden_text.join_parts(
        [
            Part("Hidden lead.", "vanish"),
            Part("# A"),
            Part("A."),
            Part("Hidden.", "low_contrast"),
            Part("# B"),
            Part("B."),
        ]
    )
    served = hidden_text.served(r.content, hidden_text.spans_json(r.spans, checked=True))
    shape = hidden_text.blank_ranges(r.content, [(s.start, s.end) for s in r.spans])
    keyed = sections.keyed(URI, r.content, [], shape=shape)
    assert [end for _, end in served.cuts] == [r.content.index("# A"), r.spans[1].end]
    lines = marks_read.section_lines(r.content, _index(secs=tuple(keyed)), hidden=served.cuts)
    served_lines = served.text.split("\n")
    assert [served_lines[lines[s.key] - 1] for s in keyed if s.path] == ["# A", "# B"]


def test_section_lines_empty_when_record_not_current() -> None:
    doc = _page(index=_index(sha="older"))
    assert marks_read.section_lines(TEXT, doc.trusted(LIVE, 3)) == {}
    assert doc.trusted(LIVE, 3) is None and _page(index=_index()).trusted(LIVE, 3) is not None


def _view(doc: ServedDocumentMarks, *path: str) -> marks_read.SectionView:
    return marks_read.section_view(doc, path, live_sha256=LIVE, live_version=3)


def test_section_view_matches_by_key_with_trusted_index() -> None:
    renamed = _mark(AUTH, ("Guide", "Old name"))  # stored before the heading was renamed
    doc = _page(renamed, index=_index())
    assert _view(doc, "Guide", "Auth").code_state == "changed"
    assert _view(doc, "Guide", "Auth").demotes
    assert _view(doc, "Billing").marks == ()


def test_falls_back_to_mark_path_when_index_is_behind() -> None:
    doc = _page(_mark(AUTH, ("Guide", "Auth")), index=_index(sha="older"))
    assert _view(doc, "Guide", "Auth").code_state == "changed"
    assert _view(doc, "Billing").code_state == "not_applicable"


def test_duplicate_headings_match_both() -> None:
    second = _mark(NOTES2, ("Guide", "Notes"), mark_id="m2")
    doc = _page(second, index=_index())
    assert _view(doc, "Guide", "Notes").demotes


def test_an_empty_bodied_headings_mark_applies_to_its_descendants() -> None:
    doc = _page(_mark(GUIDE, ("Guide",)), index=_index())
    assert _view(doc, "Guide", "Auth").demotes and _view(doc, "Guide", "Notes").demotes
    assert not _view(doc, "Billing").demotes


def _keyed(doc: ServedDocumentMarks, key: str) -> marks_read.SectionView:
    return marks_read.section_view_by_key(doc, key, live_sha256=LIVE, live_version=3)


def test_a_keyed_view_reads_only_its_own_duplicate_heading() -> None:
    """Fails when a section named by its key reads the mark of a sibling on the same
    path, with the parse record current or behind."""
    first = _mark(NOTES1, ("Guide", "Notes"))
    for index in (_index(), _index(sha="older")):
        doc = _page(first, index=index)
        assert _keyed(doc, NOTES1).demotes
        unmarked = _keyed(doc, NOTES2)
        assert (unmarked.marks, unmarked.code_state) == ((), "not_applicable")


def test_a_keyed_view_reads_its_empty_bodied_ancestors_marks() -> None:
    doc = _page(_mark(GUIDE, ("Guide",)), index=_index())
    assert _keyed(doc, AUTH).demotes and _keyed(doc, NOTES2).demotes
    assert not _keyed(doc, BILLING).demotes


def test_the_document_level_reads_no_preamble_mark_or_anchor() -> None:
    """Fails when the document level, filed on the empty path as the preamble is, reads
    the preamble's mark or tracking anchor."""
    secs = tuple(sections.keyed(URI, "intro\n\n# Guide\n\nbody\n", []))
    tracked = AnchorView(sections.PREAMBLE_KEY, (), ("r1",), ("widgets",))
    doc = _page(_mark(sections.PREAMBLE_KEY, ()), index=_index(secs=secs), tracking=(tracked,))
    level = _keyed(doc, sections.DOCUMENT_KEY)
    assert (level.marks, level.checks, level.code_state) == ((), (), "not_applicable")
    assert _keyed(doc, sections.PREAMBLE_KEY).demotes


def test_document_level_marks_apply_to_every_section() -> None:
    doc = _page(_mark(sections.DOCUMENT_KEY, ()), index=_index())
    for path in (("Guide", "Auth"), ("Billing",), ()):
        assert _view(doc, *path).demotes, path


def test_tracking_anchor_reads_fresh() -> None:
    tracked = AnchorView(AUTH, ("Guide", "Auth"), ("r1",), ("widgets",))
    doc = _page(index=_index(), tracking=(tracked,))
    assert _view(doc, "Guide", "Auth").code_state == "fresh"
    assert _view(doc, "Billing").code_state == "not_applicable"


def test_glob_only_reads_not_applicable() -> None:
    # a glob never tracks (Q-A4 reads tracking anchors only): no row, no state
    assert _view(_page(index=_index()), "Guide", "Auth").code_state == "not_applicable"


def test_unchecked_repository_reads_unknown() -> None:
    tracked = AnchorView(AUTH, ("Guide", "Auth"), ("r1",), ("widgets",))
    checks = {"r1": _check(state="not_checked", reason="no_mirror", checked_commit="")}
    doc = _page(index=_index(), tracking=(tracked,), checks=checks)
    view = _view(doc, "Guide", "Auth")
    assert view.code_state == "unknown" and [c.reason for c in view.checks] == ["no_mirror"]
    # a section naming no repository says nothing of one not checked
    assert _view(doc, "Billing").code_state == "not_applicable"


def test_returned_only_mark_reads_fresh_and_does_not_demote() -> None:
    m = _mark()
    back = marks.raise_parts(
        m,
        [_change(state="returned", commit="")],
        namespace=NS,
        source_uri=URI,
        cause="code",
        section_key=AUTH,
        section_path=("Guide", "Auth"),
        section_sha256="h",
        at=AT,
        mark_id=m.mark_id,
    )
    assert back is not None
    view = _view(_page(back, index=_index()), "Guide", "Auth")
    assert view.code_state == "fresh" and not view.demotes


def test_marks_serve_in_text_order() -> None:
    doc = _page(
        _mark(BILLING, ("Billing",), mark_id="m3"),
        _mark(AUTH, ("Guide", "Auth"), mark_id="m2"),
        _mark(sections.DOCUMENT_KEY, (), mark_id="m1"),
        index=_index(),
    )
    assert [m.mark_id for m in doc.marks] == ["m1", "m2", "m3"]


def test_metadata_only_write_keeps_section_keys() -> None:
    """A metadata-only write moves the version, not the text: the record stays current by
    its content hash, so a hit on the second `Notes` keeps to its own section's mark."""
    second = _mark(NOTES2, ("Guide", "Notes"), mark_id="m2")
    doc = _page(second, index=_index())
    view = marks_read.section_view(doc, ("Guide", "Notes"), live_sha256=LIVE, live_version=9)
    assert view.demotes and doc.trusted(LIVE, 9) is not None


def test_served_is_pure(monkeypatch: Any) -> None:

    from server.core import ch

    def no_statement(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("served ran a statement")

    monkeypatch.setattr(ch, "get_client", no_statement)
    assert not inspect.iscoroutinefunction(marks_read.served)
    assert _page(_mark(), index=_index()).marks[0].latest_commit == LATEST


def _install_reads(
    monkeypatch: Any,
    links: Any = None,
    rests: RestsOnRead | None = None,
    asked: dict[str, Any] | None = None,
    *,
    marked: Mark | None = None,
    waits: Mapping[str, str] | None = None,
) -> dict[str, frozenset[str]]:
    """Each read of `marks_for` answers one mark of KEY (`marked`, else a code mark), a
    tracked repository the caller reads and its check state; the edges read is `links`,
    else KEY's rests_on edges of `rests` and nothing more, the parse record lists the Rests
    on entries of `rests` when asked for its links, and the decisions read DECIDED. Each
    read records the reads finished when it began, and the decision read, in `asked`, the
    keys and departed keys it was asked; a read `waits` names begins only once the read
    it names has begun."""
    done: set[str] = set()
    began: dict[str, frozenset[str]] = {}
    begun: defaultdict[str, asyncio.Event] = defaultdict(asyncio.Event)
    read = rests or RestsOnRead([], [], [])

    def step(name: str, answer: Any) -> Any:
        async def run(*_a: Any, **k: Any) -> Any:
            if name == "decisions" and asked is not None:
                asked.update(extra=_a[2] if len(_a) > 2 else None, departed=k.get("departed"))
            if waits and name in waits:
                await begun[waits[name]].wait()
            began[name] = frozenset(done)
            begun[name].set()
            await asyncio.sleep(0)  # a read begun in the same round begins now
            done.add(name)
            return answer(k) if callable(answer) else answer

        return run

    row = {
        "content_sha256": LIVE,
        "doc_version": 3,
        "repo_ids": ["r1"],
        "scope_via": "tag",
        "scope_ref": "",
        "sections": sections.to_record(_index().sections),
    }
    listed = {
        "fm_links": [("decisions", a) for a in read.addresses] + [("replaces", "docs/old.md")],
        "link_warnings": json.dumps([asdict(w) for w in read.warnings]),
    }
    widgets = Repository("r1", "acme/widgets", "widgets")
    monkeypatch.setattr(marks_read, "configured_repositories", lambda _org: {"r1": widgets})
    monkeypatch.setattr(
        marks_read.document_marks, "open_reads", step("marks", {KEY: [_read(marked or _mark())]})
    )
    monkeypatch.setattr(
        marks_read.document_parses,
        "section_index",
        step("parses", lambda k: {KEY: row | listed if k.get("links") else row}),
    )
    monkeypatch.setattr(marks_read.document_anchors, "tracking_of", step("tracking", {}))
    monkeypatch.setattr(marks_read.CodeReaders, "reads_many", step("reads", {"widgets": True}))
    monkeypatch.setattr(marks_read.check_state, "check_states", step("checks", {"r1": _check()}))
    edges = PageLinks({}, rests_on={KEY: list(read.edges)})
    monkeypatch.setattr(marks_read.links_read, "page_links", links or step("links", edges))
    monkeypatch.setattr(marks_read.links_read, "serve", step("sources", NO_LINKS))
    monkeypatch.setattr(
        marks_read.decision_mark_reads, "page_decisions", step("decisions", DECIDED)
    )
    return began


DECIDED = DecisionPage({split_address(D): ReaderView(True)})  # what `_install_reads` decides


async def test_two_dependent_rounds(monkeypatch: Any) -> None:
    """Round 1 reads the open marks and the parse records together; round 2, from the
    repositories they name, the tracking sections, readability and check states
    together. The edges are read beside round 1, and what the reader may know of their
    sources once they are; nothing more."""
    began = _install_reads(monkeypatch)
    page = await marks_read.marks_for("acme", [KEY, KEY])
    first = {"marks", "parses"}
    assert set(began) == {*first, "links", "tracking", "reads", "checks", "sources"}
    assert began["marks"] == began["parses"] == began["links"] == frozenset()
    assert all(began[name] >= first for name in ("tracking", "reads", "checks"))
    assert "links" in began["sources"]
    assert marks_read.served(page)[KEY].marks[0].latest_commit == LATEST


async def test_the_edges_hold_up_no_round_and_the_rounds_no_served_source(
    monkeypatch: Any,
) -> None:
    """Fails when round 2's code reads wait for the edges, or serving the edges waits for
    round 1: a slow read on either side would add its time to the other's."""
    began = _install_reads(monkeypatch, waits={"links": "reads"})
    page = await asyncio.wait_for(marks_read.marks_for("acme", [KEY]), 1)
    assert "links" not in began["reads"] and page.links is NO_LINKS
    began = _install_reads(monkeypatch, waits={"marks": "sources"})
    page = await asyncio.wait_for(marks_read.marks_for("acme", [KEY]), 1)
    assert "marks" not in began["sources"] and page.links is NO_LINKS


async def test_a_list_page_reads_no_replacers_beside_its_marks_and_a_get_and_a_hit_page_do(
    monkeypatch: Any,
) -> None:
    """Fails when a list page's marks read also reads the replaces edges naming its
    documents, which it serves nowhere (a list row reads its replacer in `list_facts`),
    or when a get's or a search page's leaves them out."""
    asked: list[bool] = []

    async def links(*_a: Any, replaced_by: bool = False, **_k: Any) -> PageLinks:
        asked.append(replaced_by)
        return PageLinks({})

    _install_reads(monkeypatch, links)
    hit = _SearchHit(
        source_uri=URI,
        chunk_idx=0,
        content="auth",
        tags=[],
        distance=0.2,
        similarity=0.8,
        namespace=NS,
        source_class="authored",
    )
    await list_living._page_marks("acme", [KEY], set())
    await document_reads._marks("acme", KEY)
    await hit_marks.read("acme", [hit], op="knowledge.search")
    assert asked == [False, True, True]


async def test_a_get_reads_its_rests_on_list_in_round_one(monkeypatch: Any) -> None:
    """A get's Rests on entries are read with its parse record and its rests_on edges with
    its other links, and its decisions (with the list's keys, and a kept edge's key as
    departed) beside round two's code reads once the edges are read: no third round."""
    kept = ("code-shop", "decision:" + "a" * 16)
    edge = {"kind": "rests_on", "target_namespace": kept[0], "target_uri": kept[1]}
    read = RestsOnRead([edge | {"state": "deleted"}], ["/".join(kept)], [])  # type: ignore[list-item]
    asked: dict[str, Any] = {}
    began = _install_reads(monkeypatch, rests=read, asked=asked)
    page = await marks_read.marks_for("acme", [KEY], tracking=False, rests_on=True)
    assert page.rests_on == read and page.hints == {} and page.decisions is DECIDED
    assert began["parses"] == began["links"] == began["marks"] == frozenset()
    assert began["decisions"] == began["reads"] >= {"marks", "parses", "links"}
    assert asked == {"extra": [kept], "departed": [kept]}


async def test_a_page_without_a_decision_mark_reads_no_decision(monkeypatch: Any) -> None:
    asked: list[bool] = []

    async def section_index(*_a: Any, links: bool = False) -> Any:
        asked.append(links)
        return {}

    began = _install_reads(monkeypatch)
    monkeypatch.setattr(marks_read.document_parses, "section_index", section_index)
    page = await marks_read.marks_for("acme", [KEY])
    assert "decisions" not in began and asked == [False]
    assert page.rests_on is None and page.hints is None


async def test_a_read_without_tracking_reads_only_what_the_code_marks_name(
    monkeypatch: Any,
) -> None:
    """A get's read (`tracking=False`) of a document scoped to two repositories asks the
    code reads and check state of its code mark's repository alone and runs no tracking
    statement; with no code mark it has no round two."""
    asked: dict[str, list[str]] = {}

    def answer(name: str, value: Any) -> Any:
        async def run(_first: Any, wanted: Any) -> Any:
            asked[name] = sorted(wanted)
            return value

        return run

    def no_statement(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the tracking read ran a statement")

    row = {
        "content_sha256": LIVE,
        "doc_version": 3,
        "repo_ids": ["r1", "r2"],
        "scope_via": "tag",
        "scope_ref": "",
        "sections": sections.to_record(SECTIONS),
    }
    marked = {KEY: [_read(_mark())]}

    async def open_reads(*_a: Any) -> Any:
        return marked

    async def section_index(*_a: Any, **_k: Any) -> Any:
        return {KEY: row}

    known = {
        "r1": Repository("r1", "acme/widgets", "widgets"),
        "r2": Repository("r2", "acme/payments", "payments"),
    }
    monkeypatch.setattr(marks_read, "configured_repositories", lambda _org: known)
    monkeypatch.setattr(marks_read.document_marks, "open_reads", open_reads)
    monkeypatch.setattr(marks_read.document_parses, "section_index", section_index)
    monkeypatch.setattr(marks_read.document_anchors, "_default_client", no_statement)
    monkeypatch.setattr(marks_read.CodeReaders, "reads_many", answer("reads", {"widgets": True}))
    monkeypatch.setattr(marks_read.check_state, "check_states", answer("checks", {"r1": _check()}))
    page = await marks_read.marks_for("acme", [KEY], tracking=False)
    assert asked == {"reads": ["widgets"], "checks": ["r1"]}
    assert page.docs[KEY].tracking == ()
    assert marks_read.served(page)[KEY].marks[0].latest_commit == LATEST

    asked.clear()
    marked = {}
    page = await marks_read.marks_for("acme", [KEY], tracking=False)
    assert asked == {} and page.checks == {} and page.code_reads == {}


async def test_a_failed_links_read_keeps_the_code_marks(monkeypatch: Any) -> None:
    """The edges cannot be read: the page still serves its code mark, a hit on its section
    still reads changed, and its sources are unknown (null on knowledge.get), with a
    `links_unread` note. A get's Rests on list is unread too, and its decision marks are
    still read."""

    async def fails(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("clickhouse is away")

    _install_reads(monkeypatch, fails)
    degradations.begin()
    page = await marks_read.marks_for("acme", [KEY])
    assert any("links_unread" in n for n in degradations.current())
    doc = marks_read.served(page)[KEY]
    assert [m.cause for m in doc.marks] == ["code"] and doc.sources is None
    view = marks_read.section_view(doc, ["Guide", "Auth"], live_sha256=LIVE, live_version=3)
    assert view.code_state == "changed" and doc.built_from is None

    asked: dict[str, Any] = {}
    decided = stored_decision_mark(namespace=NS, source_uri=URI)
    _install_reads(monkeypatch, fails, RestsOnRead([], [D], []), asked, marked=decided)
    page = await marks_read.marks_for("acme", [KEY], tracking=False, rests_on=True)
    assert page.rests_on is None and page.decisions is DECIDED
    assert asked == {"extra": None, "departed": None}  # the decision marks alone


async def test_an_empty_page_reads_nothing(monkeypatch: Any) -> None:
    def no_read(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("an empty page read something")

    monkeypatch.setattr(marks_read, "configured_repositories", lambda _org: {})
    monkeypatch.setattr(marks_read.document_marks, "open_reads", no_read)
    page = await marks_read.marks_for("acme", [])
    assert page.docs == {} and marks_read.served(page) == {}


def _history_page(
    *reads: OpenRead, reads_code: dict[str, bool] | None = None, links: ServedLinks = NO_LINKS
) -> list[Any]:
    page = PageMarks(
        org="acme",
        docs={KEY: DocumentMarks(KEY, _index(), tuple(reads), ())},
        code_reads={"widgets": True} if reads_code is None else reads_code,
        checks={"r1": _check()},
        names={"r1": "widgets"},
        links=links,
    )
    owner = TextOwner(kind="loom")
    return marks_read.mark_outs(marks_read.served(page)[KEY], owner=owner, mode="publish")


def _closed_by_text() -> Mark:
    close = marks.Close(
        how="text_changed",
        by="human:ada",
        by_kind="person",
        channel="dashboard",
        at=datetime(2026, 12, 3, 8, 0),
        revision=4,
        commit=LATEST,
        commit_author=AUTHOR,
    )
    m = _mark()
    closed = marks.close_parts(m, {p["key"] for p in m.parts}, close)
    assert closed is not None
    return closed


def test_history_serves_when_and_how_each_episode_closed() -> None:
    """AC 3 as served: when it opened, from which commit, when it cleared, by whom (name,
    kind, channel), how and in which revision; a closed episode has no note, its state
    is its last close's parts' and its repositories every part's."""
    (out,) = _history_page(_read(_closed_by_text()))
    assert (out.since, out.first_commit, out.latest_commit) == (AT, LATEST, LATEST)
    assert (out.state, out.repos) == ("changed", ["r1"])
    assert out.closed is not None
    assert (out.closed.how, out.closed.by, out.closed.by_kind, out.closed.by_channel) == (
        "text_changed",
        "human:ada",
        "person",
        "dashboard",
    )
    assert (out.closed.at, out.closed.revision, out.closed.commit) == (
        datetime(2026, 12, 3, 8, 0),
        4,
        LATEST,
    )
    assert (out.note, out.cannot_check_note, out.trust, out.demotes) == ("", "", "back", False)
    (part,) = out.parts
    assert part.closed is not None and part.closed.commit_author == AUTHOR
    open_out = _history_page(_read(_mark()))[0]
    assert open_out.closed is None and open_out.note


def test_history_names_the_replacer_of_a_replaced_close_as_its_reader_may_know_it() -> None:
    close = marks.Close(
        how="replaced", by="human:ada", by_kind="person", channel="cli", at=AT, replaced_edge="e9"
    )
    m = _mark()
    replaced = marks.close_parts(m, {p["key"] for p in m.parts}, close)
    assert replaced is not None

    def served(replacer: ServedReplacer) -> Any:
        links = ServedLinks({}, {}, replacer_of_edge={"e9": replacer})
        (out,) = _history_page(_read(replaced), links=links)
        assert out.closed is not None and out.parts[0].closed is not None
        got = out.closed.replaced_by
        assert got is not None and out.parts[0].closed.replaced_by == got
        return got.model_dump()

    new = ServedReplacer(True, NS, "doc://new.md", "doc://new.md", "New")
    assert served(new) == {
        "readable": True,
        "namespace": NS,
        "source_uri": "doc://new.md",
        "title": "New",
    }
    assert served(ServedReplacer(False)) == {
        "readable": False,
        "namespace": "",
        "source_uri": "",
        "title": "",
    }
    (text,) = _history_page(_read(_closed_by_text()), links=ServedLinks({}, {}))
    assert text.closed is not None and text.closed.replaced_by is None


def test_history_redacts_a_close_commit_for_non_readers() -> None:
    (out,) = _history_page(_read(_closed_by_text()), reads_code={"widgets": False})
    assert out.closed is not None and (out.closed.commit, out.closed.commit_author) == ("", "")
    assert out.closed.by == "human:ada" and out.latest_commit == ""


def test_history_serves_an_orphan_episode_as_interrupted() -> None:
    """D-106: an episode history reads open whose id the open table does not hold for its
    section is served closed `interrupted`, naming no one; one it holds is served open."""
    orphan = _mark(mark_id="m0")
    held = _mark(NOTES1, ("Guide", "Notes"), mark_id="m2")
    closed = _closed_by_text()
    served = marks_read.with_history([_read(held)], [_read(orphan), _read(held), _read(closed)])
    by_id = {r.mark.mark_id: r for r in served}
    assert [r.mark.mark_id for r in served] == ["m0", "m2", "m1"]
    assert by_id["m2"].mark.open and not by_id["m0"].mark.open
    outs = {o.mark_id: o for o in _history_page(*served)}
    gone = outs["m0"].closed
    assert gone is not None and (gone.how, gone.by, gone.by_kind, gone.at) == (
        "interrupted",
        "",
        "",
        AT,
    )
    assert [p.closed.how for p in outs["m0"].parts if p.closed] == ["interrupted"]
    assert outs["m2"].closed is None


def test_history_keeps_an_open_mark_its_episodes_did_not_reach() -> None:
    held = _mark(mark_id="m5")
    assert [r.mark.mark_id for r in marks_read.with_history([_read(held)], [])] == ["m5"]


async def test_history_reads_the_episodes_beside_the_open_marks(monkeypatch: Any) -> None:
    done: set[str] = set()
    began: dict[str, frozenset[str]] = {}

    def step(name: str, answer: Any) -> Any:
        async def run(*_a: Any, **_k: Any) -> Any:
            began[name] = frozenset(done)
            await asyncio.sleep(0)
            done.add(name)
            return answer

        return run

    row = {
        "content_sha256": LIVE,
        "doc_version": 3,
        "repo_ids": ["r1"],
        "scope_via": "tag",
        "scope_ref": "",
        "sections": sections.to_record(SECTIONS),
    }
    widgets = Repository("r1", "acme/widgets", "widgets")
    monkeypatch.setattr(marks_read, "configured_repositories", lambda _org: {"r1": widgets})
    monkeypatch.setattr(marks_read.document_marks, "open_reads", step("marks", {}))
    monkeypatch.setattr(
        marks_read.document_marks, "history_reads", step("history", [_read(_mark())])
    )
    monkeypatch.setattr(marks_read.document_parses, "section_index", step("parses", {KEY: row}))
    monkeypatch.setattr(marks_read.document_anchors, "tracking_of", step("tracking", {}))
    monkeypatch.setattr(marks_read.CodeReaders, "reads_many", step("reads", {"widgets": True}))
    monkeypatch.setattr(marks_read.check_state, "check_states", step("checks", {"r1": _check()}))
    monkeypatch.setattr(marks_read.links_read, "page_links", step("links", PageLinks({})))
    monkeypatch.setattr(marks_read.links_read, "serve", step("sources", NO_LINKS))
    page = await marks_read.marks_for("acme", [KEY], history=True)
    assert began["history"] == frozenset() and began["tracking"] >= {"marks", "history"}
    (served,) = marks_read.served(page)[KEY].marks
    assert served.closed is not None and served.closed.how == "interrupted"
