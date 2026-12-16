"""What a page built from other documents is told when one of them changes, as its reader
may know of the source: the address and revisions of a source they read, the state alone
of one they cannot.

A defect these fail on: a note that names a source its reader cannot read; a page with
several changed sources that names none or all, or says "built from" twice; a check
that is not the note's last words; a deleted source worded as revised; a source back to
its text read as an alarm, or one its reader cannot read named as back; a source back to
its text worded as code (an empty name), or the others back dropped; a replacer its
reader cannot read named; a frontmatter entry not linked with no reason."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

from server.knowledge.domain import mark_notes
from server.knowledge.domain.document_links import UNVERIFIED, LinkWarning
from server.knowledge.domain.mark_notes import ServedPart, ServedSource
from server.knowledge.domain.text_owner import LOOM_OWNER
from tests.unit._served_marks import mark, part

PAGE_NS = "docs"


def _source(uri: str = "kb/a.md", **over: Any) -> ServedSource:
    base = ServedSource(
        readable=True,
        state="revised",
        namespace=PAGE_NS,
        source_uri=uri,
        display=uri,
        title="A",
        revision=3,
        revision_now=4,
    )
    return replace(base, **over)


_UNREAD = ServedSource(False, "revised", "", "", "", "", 0, 0)


def _part(key: str, state: str = "revised", source: ServedSource | None = None) -> ServedPart:
    return part(
        key=key,
        kind="derived_from",
        channel="",
        declared="",
        repo_id="",
        code_namespace="",
        state=state,
        change_kind="",
        anchored_commit="",
        first_commit="",
        latest_commit="",
        latest_author="",
        place=None,
        was=None,
        source=source if source is not None else _source(),
    )


def _mark(*parts: ServedPart, total: int = 1) -> Any:
    return mark(
        *parts,
        cause="source",
        section_key="",
        section="",
        section_path=(),
        repo_ids=(),
        code_namespaces=(),
        repo_labels=(),
        change_readable=all(p.source is not None and p.source.readable for p in parts),
        first_commit="",
        latest_commit="",
        latest_commit_author="",
        sources_total=total,
    )


def _note(m: Any) -> str:
    mode = mark_notes.write_mode(LOOM_OWNER)
    return mark_notes.mark_note(m, None, owner=LOOM_OWNER, mode=mode, draft_clears=False)


def test_a_revised_source_names_its_revisions() -> None:
    assert _note(_mark(_part("e1"))) == (
        "built from kb/a.md, now revision 4, was 3: check it before relying on this page"
    )


def test_a_source_in_another_namespace_names_it() -> None:
    src = _source(namespace="team", display="team/kb/a.md")
    assert _note(_mark(_part("e1", source=src))).startswith("built from team/kb/a.md, now")


def test_a_deleted_source() -> None:
    assert _note(_mark(_part("e1", "deleted", _source(state="deleted")))) == (
        "built from kb/a.md, which was deleted: check it before relying on this page"
    )


def test_a_source_no_longer_available_is_named_by_its_state_alone() -> None:
    gone = ServedSource(False, "gone", "", "", "", "", 0, 0)
    assert _note(_mark(_part("e1", "gone", gone))) == (
        "a document it was built from is no longer available: check before relying on this page"
    )


def test_a_source_the_reader_cannot_read_names_nothing_of_it() -> None:
    revised = _note(_mark(_part("e1", source=_UNREAD)))
    deleted = _note(_mark(_part("e1", "deleted", replace(_UNREAD, state="deleted"))))
    assert revised == "a source you cannot read changed since this page was built"
    assert deleted == "a source you cannot read is no longer available"
    m = _mark(_part("e1", source=_UNREAD))
    assert mark_notes.cannot_check_note(m) == mark_notes.TEMPLATES["cannot_check.source"]


def test_several_changed_sources_lead_with_a_deleted_one_and_count_the_rest() -> None:
    a = _part("e1", source=_source("kb/a.md"))
    b = _part("e2", "deleted", _source("kb/b.md", state="deleted"))
    note = _note(_mark(a, b, total=5))
    assert note == (
        "built from 5 documents, 2 changed since: kb/b.md was deleted; check them before "
        "relying on this page"
    )
    back = _part("e3", "returned", _source("kb/c.md", state="returned"))
    assert _note(_mark(a, _part("e2", source=_source("kb/b.md")), back, total=5)) == (
        "built from 5 documents, 2 changed since: kb/a.md is now revision 4, was 3; +1 more; "
        "check them before relying on this page"
    )
    gone = _part("e5", "gone", ServedSource(False, "gone", "", "", "", "", 0, 0))
    assert _note(_mark(_part("e4", source=_UNREAD), gone, total=3)) == (
        "built from 3 documents, 2 changed since: one you cannot read changed; check them "
        "before relying on this page"
    )


def test_one_changed_source_counts_the_other_parts_before_its_check() -> None:
    back = _part("e2", "returned", _source("kb/b.md", state="returned"))
    assert _note(_mark(_part("e1"), back, total=2)) == (
        "built from kb/a.md, now revision 4, was 3; +1 more: check it before relying on this page"
    )


def test_a_source_back_to_its_text_is_no_alarm() -> None:
    back = _part("e1", "returned", _source(state="returned"))
    assert _note(_mark(back)) == "kb/a.md is back to the text this page was built from"
    unread_back = _part("e1", "returned", replace(_UNREAD, state="returned"))
    assert _note(_mark(unread_back)) == ""


def test_several_sources_back_name_the_first_readable_and_count_the_rest() -> None:
    unread = _part("e1", "returned", replace(_UNREAD, state="returned"))
    b = _part("e2", "returned", _source("kb/b.md", state="returned"))
    c = _part("e3", "returned", _source("kb/c.md", state="returned"))
    assert _note(_mark(unread, b, c, total=3)) == (
        "kb/b.md is back to the text this page was built from; +2 more"
    )


def test_code_back_and_a_source_back_on_one_hit_are_worded_apart() -> None:
    code_back = mark(part(state="returned", change_kind="", place=None), demotes=False)
    source_back = _mark(_part("e1", "returned", _source(state="returned")))
    mode = mark_notes.write_mode(LOOM_OWNER)
    note = mark_notes.hit_note(
        [code_back, source_back], [], owner=LOOM_OWNER, mode=mode, draft_clears=False
    )
    assert note == (
        " (code is back to the text this section was written against: `validateToken`; +1 more)"
    )
    assert _note(source_back) == "kb/a.md is back to the text this page was built from"


def test_the_synthesis_line_names_the_first_changed_source() -> None:
    a = _part("e1", source=_source("kb/a.md"))
    b = _part("e2", "deleted", _source("kb/b.md", state="deleted"))
    assert mark_notes.synth_stale_line(_mark(a, b, total=2)) == (
        "[Loom: this page may be stale: built from kb/b.md, which was deleted: check it "
        "before relying on this page]"
    )


def test_a_replaced_hit_leads_with_its_replacer_as_its_reader_may_know_it() -> None:
    mode = mark_notes.write_mode(LOOM_OWNER)
    shown = mark_notes.ServedReplacer(True, "team", "kb/new.md", "team/kb/new.md", "New")
    note = mark_notes.hit_note(
        (), (), owner=LOOM_OWNER, mode=mode, draft_clears=False, replaced_by=shown
    )
    assert note == " (replaced by [team/kb/new.md] New: read that one instead)"
    hidden = mark_notes.ServedReplacer(False)
    assert mark_notes.replaced_line(hidden) == "replaced by a document you cannot read"
    untitled = mark_notes.ServedReplacer(True, PAGE_NS, "kb/new.md", "kb/new.md", "")
    assert mark_notes.replaced_line(untitled) == "replaced by [kb/new.md]: read that one instead"


def test_each_link_warning_says_why_its_entry_is_not_linked() -> None:
    texts = [
        mark_notes.link_warning_text(LinkWarning("replaces_unknown", "replaces", "kb/x.md")),
        mark_notes.link_warning_text(
            LinkWarning("replaces_unknown", "supersedes", "knowledge:t/x.md", UNVERIFIED)
        ),
        mark_notes.link_warning_text(LinkWarning("bad_syntax", "replaces", "../../x", "leaves")),
        mark_notes.link_warning_text(LinkWarning("limit_exceeded", "replaces", "", "12")),
    ]
    assert texts == [
        "Stored; replaces: kb/x.md is not linked: it names no document you can write.",
        "Stored; supersedes: knowledge:t/x.md is not linked yet: the next save by a person or "
        "an agent links it.",
        "Stored; replaces: ../../x is not a document address (leaves).",
        "Stored; only the first 10 replaces and supersedes entries are linked.",
    ]
