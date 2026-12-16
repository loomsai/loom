"""The sentence a guarded knowledge write answers when it stored nothing, and how it names
the writer of the live revision."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone

import pytest

from server.knowledge.domain import mark_notes
from server.knowledge.domain.sources import REPO_DOCUMENTS_ACTOR, SYNC_WORKER_ACTOR
from server.knowledge.domain.write_outcome import DocumentCurrent

URI = "docs/specs/auth.md"
AT = datetime(2026, 12, 12, 10, 4, 31)


def _current(revision: int = 7, actor: str = "process:ci-bot") -> DocumentCurrent:
    return DocumentCurrent(
        revision=revision, content_sha256="sha", actor=actor, written_at=AT if revision else None
    )


def test_three_conflict_sentences() -> None:
    assert mark_notes.conflict_note(URI, _current(), expected=6) == (
        "Not written: docs/specs/auth.md is at revision 7 (by ci-bot (agent), 2026-12-12 "
        "10:04 UTC); you read 6. Read it again (knowledge.get) and redo your edit on it."
    )
    assert mark_notes.conflict_note(URI, _current(), expected=0) == (
        "Not written: a document already exists at docs/specs/auth.md (revision 7)."
    )
    nothing = DocumentCurrent(revision=0, content_sha256="", actor="", written_at=None)
    assert mark_notes.conflict_note(URI, nothing, expected=6) == (
        "Not written: no document is live at docs/specs/auth.md; you read revision 6. Read "
        "it again (knowledge.get) before you write it."
    )


@pytest.mark.parametrize("expected", [0, 6])
def test_a_live_document_no_write_numbered(expected: int) -> None:
    """A live revision 0 matches no guard: the sentence says to write it once without one,
    not to read it again and resend, which would conflict forever."""
    live = DocumentCurrent(revision=0, content_sha256="sha", actor="", written_at=AT)
    assert mark_notes.conflict_note(URI, live, expected=expected) == (
        "Not written: docs/specs/auth.md has no revision number yet, so expected_revision "
        "cannot name it. Read it again (knowledge.get), redo your edit on it and send it "
        "without expected_revision."
    )


def test_a_revision_with_no_writer_is_named_by_its_time() -> None:
    """A server without sign-in records no writer: the sentence names none rather than
    an empty one."""
    assert mark_notes.conflict_note(URI, _current(actor=""), expected=6) == (
        "Not written: docs/specs/auth.md is at revision 7 (written 2026-12-12 10:04 UTC); "
        "you read 6. Read it again (knowledge.get) and redo your edit on it."
    )


@pytest.mark.parametrize(
    ("actor", "label"),
    [
        ("human:dana", "dana (person)"),
        ("process:ci-bot", "ci-bot (agent)"),
        ("process:cli:rechunk", "cli:rechunk (agent)"),
        (SYNC_WORKER_ACTOR, "a document source's sync"),
        (REPO_DOCUMENTS_ACTOR, "the code index, from a repository's Markdown file"),
        ("worker:namespace_gc", "Loom (namespace_gc)"),
        ("", ""),
    ],
)
def test_actor_label(actor: str, label: str) -> None:
    assert mark_notes.actor_label(actor) == label


def test_written_when_is_utc() -> None:
    assert mark_notes.written_when(AT) == "2026-12-12 10:04 UTC"
    later = AT.replace(tzinfo=UTC).astimezone(timezone(timedelta(hours=2)))
    assert mark_notes.written_when(later) == "2026-12-12 10:04 UTC"
    assert mark_notes.written_when(None) == ""


def test_every_sentence_ends_with_a_full_stop() -> None:
    assert all(t.endswith(".") for t in mark_notes.REFUSALS.values())
