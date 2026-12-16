"""The file hook's sentences (`mark_notes`): the edit line per write mode, its short form,
the overflow calls, the checkout lines of a marked repository section, a covering row's
lines and the notice of a repository whose Markdown files are not documents."""

from __future__ import annotations

from dataclasses import replace
from typing import Any, get_args

import pytest

from server.core.invisible_chars import escape_invisible
from server.knowledge.domain import mark_notes
from server.knowledge.domain.covering_rank import tokens
from server.knowledge.domain.mark_notes import HookRow, ServedPlace, WriteMode
from server.knowledge.domain.text_owner import LOOM_OWNER, TextOwner
from tests.unit._served_marks import LATEST, REPO, check, mark, part

LOCATION = "docs/specs/auth.md › Token validation"
HEAD = f"{LOCATION} describes validateToken in this file"
SOURCE = TextOwner(kind="source", source_name="Confluence")
FILE = TextOwner(kind="file")
STALE = "; when your change reaches trunk the section will be marked possibly stale: "
_TAILS: dict[WriteMode, tuple[TextOwner, str]] = {
    "publish": (LOOM_OWNER, f"{STALE}update it then with knowledge.upsert."),
    "draft": (LOOM_OWNER, f"{STALE}your update will be held as a draft for review."),
    "protected": (LOOM_OWNER, f"{STALE}it is protected, so tell the user what should change."),
    "repository": (
        REPO,
        "; if your change makes that section wrong, update it in the same pull request.",
    ),
    "source": (SOURCE, "; fix it in Confluence after the merge."),
    "source_draft": (SOURCE, "; fix it in Confluence after the merge."),
    "source_protected": (SOURCE, "; fix it in Confluence after the merge."),
    "file": (FILE, f"{STALE}upload a new revision then."),
    "file_protected": (FILE, f"{STALE}it is protected, so tell the user what should change."),
    "file_refused": (
        FILE,
        f"{STALE}uploads by agents are refused here, so tell the user a new revision is needed.",
    ),
}


@pytest.mark.parametrize("mode", get_args(WriteMode))
def test_edit_line_wording_per_mode(mode: WriteMode) -> None:
    """Fails when a write mode's edit line drifts from App. B §B.2, or a protected or
    Agent-drafts ingested document is told to upload a new revision (D-129)."""
    owner, tail = _TAILS[mode]
    assert mark_notes.edit_line(LOCATION, "validateToken", owner, mode) == HEAD + tail


def test_edit_line_short_is_location_and_symbol() -> None:
    short = mark_notes.edit_line_short(LOCATION, "validateToken")
    assert short == f"{HEAD}." and tokens(short) <= 20


def test_overflow_lines_singular_plural_and_template() -> None:
    """Fails when the count is not worded by number, the template loses its `{n}`, or a
    value is not JSON-quoted (a quote in a path would end the argument)."""
    assert mark_notes.overflow_line(1, "src/a.py", "widgets", edit=False) == (
        '  1 more covering section: loom_op knowledge.covering {path: "src/a.py", repo: "widgets"}'
    )
    assert mark_notes.overflow_line(3, "src/a.py", "widgets", edit=False).startswith(
        "  3 more covering sections: "
    )
    assert mark_notes.overflow_line(1, "src/a.py", "widgets", edit=True).startswith(
        "1 more section describes code in this file: "
    )
    assert mark_notes.overflow_line(2, 'src/"x".py', "widgets", edit=True) == (
        "2 more sections describe code in this file: loom_op knowledge.covering "
        '{path: "src/\\"x\\".py", repo: "widgets"}'
    )
    assert mark_notes.overflow_template("src/a.py", "widgets") == (
        mark_notes.overflow_line(9, "src/a.py", "widgets", edit=True).replace("9", "{n}", 1)
    )
    assert mark_notes.marks_overflow_line(2, "code-w", "repo-doc:r1:a.md") == (
        '  2 more marked sections: loom_op knowledge.outline {namespace: "code-w", '
        'source_uri: "repo-doc:r1:a.md"}'
    )


def test_a_hidden_character_in_a_call_stays_a_json_escape() -> None:
    """Fails when a character that renders as nothing reaches a ready-to-run call as
    itself: the hook's line escape would rewrite it and the call name another path."""
    line = mark_notes.overflow_line(2, "src/a\u200bb.py", "widgets", edit=False)
    assert line.endswith('{path: "src/a\\u200bb.py", repo: "widgets"}')
    assert escape_invisible(line) == line


def test_checkout_lines_and_gone_names() -> None:
    """Fails when a name whose citation keeps the mark open after the merge is not named
    (a missing or unresolved part's declared name, a moved or changed part's old name),
    or when a part whose name still resolves is."""
    missing = part(key="p1", state="missing", declared="src/a.ts#parseToken", was=None, place=None)
    unresolved = part(key="p2", state="unresolved", declared="#oldName", was=None, place=None)
    renamed = part(key="p3", state="moved", change_kind="")
    same = part(key="p4", place=ServedPlace("src/auth/x.ts", "validateToken", 1, 2))
    lines = mark_notes.checkout_lines(
        LOCATION, mark(missing, unresolved, renamed, same), note="the note"
    )
    assert lines.gone_names == ("parseToken", "oldName", "validateToken")
    assert lines.marking_commit == LATEST
    assert lines.still_names["validateToken"] == (
        f"    {LOCATION}: your checkout changes this section but still names validateToken: "
        "the section names `validateToken`, which is now `verifyToken`: update that name"
    )
    assert lines.still_names["oldName"].endswith(
        mark_notes.TEMPLATES["edit.inline"].format(declared="#oldName")
    )
    assert lines.changes == (
        f"    {LOCATION}: your checkout changes this section; the mark clears when your change "
        "reaches trunk, no confirm needed"
    )
    assert lines.predates == (
        f"    {LOCATION}: your checkout predates a1b2c3d4e5f6, which marked this section: the note"
    )


def _row(**over: Any) -> HookRow:
    base = HookRow(
        location=LOCATION,
        owner=REPO,
        mode="repository",
        anchor_kind="symbol",
        anchor_declared="src/auth/token.ts#validateToken",
        actor="worker:repo-documents",
        namespace="code-widgets",
        source_uri="repo-doc:r1:docs/specs/auth.md",
        section_path=("Token validation",),
        served=(),
        checks=(),
    )
    return replace(base, **over)


def test_a_covering_rows_lines() -> None:
    """Fails when a row's line loses its anchor phrase, an unmarked row gets a note, a
    marked row's note keeps the hit note's leading space, or a Loom document's pointer is
    not a ready-to-run outline call with its section path (D-132)."""
    plain = mark_notes.hook_row_lines(_row())
    assert plain.line == f"  - {LOCATION} (describes validateToken)"
    assert plain.short_line == f"  - {LOCATION}" and plain.note == ""
    assert plain.pointer == f"    Read it in your checkout: {LOCATION}"
    marked = mark_notes.hook_row_lines(_row(served=(mark(),), checks=(check(),)))
    assert marked.note.startswith("    (code_state=changed) (the code this section")
    loom = mark_notes.hook_row_lines(
        _row(owner=LOOM_OWNER, mode="publish", anchor_kind="glob", anchor_declared="src/**")
    )
    assert loom.line == f"  - {LOCATION} (covers src/**)"
    assert loom.pointer == (
        '    Read it: loom_op knowledge.outline {namespace: "code-widgets", source_uri: '
        '"repo-doc:r1:docs/specs/auth.md", section_path: ["Token validation"]}'
    )
    agent = mark_notes.hook_row_lines(_row(anchor_kind="file", actor="process:ci-bot"))
    assert agent.line == f"  - {LOCATION} (covers this file), by ci-bot (agent)"
    person = mark_notes.hook_row_lines(_row(actor="human:dana"))
    assert person.line == plain.line


def test_a_calls_non_ascii_values_read_as_themselves() -> None:
    """Fails when a ready-to-run call writes a namespace, an address or a heading in
    another script as `\\uXXXX` runs, which an agent reads badly and pays tokens for."""
    wide = _row(
        owner=LOOM_OWNER,
        mode="publish",
        namespace="équipe",
        source_uri="specs/認証.md",
        section_path=("トークン検証",),
    )
    assert mark_notes.hook_row_lines(wide).pointer == (
        '    Read it: loom_op knowledge.outline {namespace: "équipe", source_uri: '
        '"specs/認証.md", section_path: ["トークン検証"]}'
    )
    assert mark_notes.overflow_line(2, "src/認証.py", "équipe", edit=False).endswith(
        '{path: "src/認証.py", repo: "équipe"}'
    )
    assert mark_notes.marks_overflow_line(2, "équipe", "認証.md").endswith(
        '{namespace: "équipe", source_uri: "認証.md"}'
    )


def test_documents_off_notice_is_one_text_for_every_client() -> None:
    """Fails when the notice names the repository's Markdown with the wrong possessive,
    words who may turn it on wrongly, or carries the agent's instruction (D-146)."""
    assert mark_notes.documents_off_notice("widgets", can_enable=True) == (
        "Loom can mark docs in widgets when the code they describe changes. Turning it on also "
        "puts widgets' Markdown in loom_search and the file hook for everyone who reads widgets, "
        "and makes Loom's copies read-only (you edit the file and commit). Run loom docs enable "
        "--repo widgets in your terminal."
    )
    other = mark_notes.documents_off_notice("payments-svc", can_enable=False)
    assert "payments-svc's Markdown" in other
    assert other.endswith(
        "Ask an admin of payments-svc to run loom docs enable --repo payments-svc."
    )
    assert "Don't run" not in other
    assert mark_notes.DOCUMENTS_OFF_AGENT.startswith("Don't run loom docs enable yourself")
