"""`server.cli.native_entries` turns Claude Code topic files and Codex memory sections into
the entries `loom import-native-memory` writes: one per note, under a key a later import
finds again, typed from the note's own frontmatter or heading."""

from __future__ import annotations

import os
import re
from datetime import UTC, datetime
from pathlib import Path

from server.cli import native_entries as ne

T0 = datetime(2026, 11, 1, 12, 0, tzinfo=UTC)
PROJECT = Path("/work/acme")
CHECKOUTS = (PROJECT,)


def _note(folder: Path, name: str, text: str, at: datetime = T0) -> Path:
    path = folder / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    os.utime(path, (at.timestamp(), at.timestamp()))
    return path


def _by_key(entries: list[ne.NativeEntry]) -> dict[str, ne.NativeEntry]:
    return {e.key: e for e in entries}


def test_claude_entry_per_topic_file(tmp_path: Path) -> None:
    """Fails when the index, a hidden or non-Markdown file, or an empty note becomes an
    entry, or when a topic file's text, type or times are read wrong."""
    later = datetime(2026, 11, 5, tzinfo=UTC)
    _note(tmp_path, "MEMORY.md", "- [Testing](feedback_testing.md) — run the focused tests\n")
    _note(
        tmp_path,
        "feedback_testing.md",
        "---\nname: Testing\ndescription: run the focused tests first\ntype: feedback\n"
        "metadata:\n  originSessionId: S-1\n  modified: 2026-11-05T00:00:00Z\n---\n"
        "Why: the full suite takes an hour.\n",
    )
    _note(tmp_path, "project_layout.md", "---\ntype: project\n---\nThe server is in server/.\n")
    _note(tmp_path, "user_role.md", "---\ntype: user\n---\nA backend engineer.\n")
    _note(tmp_path, "empty.md", "---\ntype: project\n---\n\n")
    _note(tmp_path, ".hidden.md", "not a note")
    _note(tmp_path, "notes.txt", "not a note")
    _note(tmp_path, "huge.md", "x" * (ne.MAX_VALUE_CHARS + 1))

    got = _by_key(ne.claude_entries(tmp_path, "0123456789"))

    assert sorted(got) == [
        "native/claude-code/0123456789/feedback-testing",
        "native/claude-code/0123456789/huge",
        "native/claude-code/0123456789/project-layout",
        "native/claude-code/0123456789/user-role",
    ]
    feedback = got["native/claude-code/0123456789/feedback-testing"]
    assert feedback.value == "run the focused tests first\n\nWhy: the full suite takes an hour."
    assert (feedback.rel, feedback.native_type, feedback.memory_type) == (
        "feedback_testing.md",
        "feedback",
        "preference",
    )
    assert (feedback.origin_session, feedback.personal, feedback.skip) == ("S-1", False, "")
    # `modified` is later than the file's mtime: the later of the two is the last change.
    assert feedback.written_at == later
    layout = got["native/claude-code/0123456789/project-layout"]
    assert (layout.native_type, layout.memory_type, layout.origin_session) == (
        "project",
        "semantic",
        "",
    )
    assert layout.written_at == T0
    assert got["native/claude-code/0123456789/user-role"].personal is True
    assert got["native/claude-code/0123456789/huge"].skip == ne.TOO_LONG


def test_stale_modified_never_hides_an_edit(tmp_path: Path) -> None:
    _note(
        tmp_path,
        "a.md",
        "---\ntype: project\nmetadata:\n  modified: 2020-01-01T00:00:00Z\n---\nbody\n",
    )
    (entry,) = ne.claude_entries(tmp_path, "s")
    assert entry.written_at == T0


def test_type_top_level_or_metadata(tmp_path: Path) -> None:
    _note(tmp_path, "a.md", "---\ntype: Feedback\n---\nbody a\n")
    _note(tmp_path, "b.md", "---\nmetadata:\n  type: user\n---\nbody b\n")
    _note(tmp_path, "c.md", "no frontmatter\n")
    _note(tmp_path, "d.md", "---\ntype: [not, a, string]\n---\nbody d\n")
    _note(tmp_path, "e.md", "---\ntype: : bad\n  yaml\n---\nbody e\n")
    # YAML reads the scalar as a date and raises ValueError, not YAMLError.
    _note(tmp_path, "f.md", "---\nmetadata:\n  modified: 2024-02-30\n---\nbody f\n")
    got = {e.rel: e for e in ne.claude_entries(tmp_path, "s")}
    assert {rel: (e.native_type, e.memory_type) for rel, e in got.items() if not e.skip} == {
        "a.md": ("feedback", "preference"),
        "b.md": ("user", "preference"),
        "c.md": ("", "semantic"),
        "d.md": ("", "semantic"),
    }
    assert got["b.md"].personal and not got["a.md"].personal
    assert got["c.md"].value == "no frontmatter"
    assert got["e.md"].skip == ne.UNKNOWN_FORMAT
    assert got["f.md"].skip == ne.UNKNOWN_FORMAT


def test_codex_v2_sections(tmp_path: Path) -> None:
    """Fails when the summary's index section is imported, a section is read under the
    project scope, or the sections about the person are not marked personal."""
    _note(
        tmp_path,
        "memory_summary.md",
        "v1\n## User Profile\nA backend engineer.\n## User preferences\nShort answers.\n"
        "## General Tips\nRun make lint.\n## What's in Memory\n- MEMORY.md\n"
        "## Release Notes\nTag from main.\n## Empty\n\n",
    )
    got = _by_key(ne.codex_entries(tmp_path, CHECKOUTS, "0123456789", "global"))
    stem = "native/codex/global/memory_summary"
    assert {k: (e.native_type, e.memory_type, e.personal) for k, e in got.items()} == {
        f"{stem}#user-profile": ("profile", "preference", True),
        f"{stem}#user-preferences": ("preferences", "preference", True),
        f"{stem}#general-tips": ("tips", "semantic", False),
        f"{stem}#release-notes": ("release-notes", "semantic", False),
    }
    tips = got[f"{stem}#general-tips"]
    assert (tips.value, tips.rel, tips.project, tips.written_at) == (
        "Run make lint.",
        "memory_summary.md",
        False,
        T0,
    )


_V1 = """# Task Group: acme server
applies_to: cwd=/work/other

## Reusable knowledge
Another project's group of the same name.

# Task Group: acme server
scope: server work
applies_to: cwd={project}/server; reuse_rule=same repo

## Task 1: fix the build
outcome: done

## User preferences
Small commits.

## Reusable knowledge
make lint runs ruff.

## Failures and how to do differently
The suite needs ClickHouse.

# Task Group: other repo
applies_to: cwd=/work/other

## Reusable knowledge
Not this project.

# Task Group: acme server
applies_to: cwd={project}

## Reusable knowledge
Second group with the same name.
"""


def test_codex_v1_groups_under_project_only(tmp_path: Path) -> None:
    """Fails when another project's task group, or a group's task log, is imported, or
    when another project's group of the same name shifts this project's keys."""
    _note(tmp_path, "MEMORY.md", _V1.format(project=PROJECT))
    got = _by_key(ne.codex_entries(tmp_path, CHECKOUTS, "0123456789", "global"))
    stem = "native/codex/0123456789/MEMORY"
    assert {k: (e.native_type, e.personal, e.value) for k, e in got.items()} == {
        f"{stem}#acme-server/user-preferences": ("preferences", True, "Small commits."),
        f"{stem}#acme-server/reusable-knowledge": ("knowledge", False, "make lint runs ruff."),
        f"{stem}#acme-server/failures-and-how-to-do-differently": (
            "failures",
            False,
            "The suite needs ClickHouse.",
        ),
        f"{stem}#acme-server-2/reusable-knowledge": (
            "knowledge",
            False,
            "Second group with the same name.",
        ),
    }
    assert all(e.project and e.rel == "MEMORY.md" for e in got.values())
    assert ne.codex_entries(tmp_path, (Path("/work/elsewhere"),), "p-elsewhere", "global") == []
    # A sibling whose name only starts with the project's is not under it.
    assert ne.codex_entries(tmp_path, (Path("/work/acm"),), "p-acm", "global") == []


def test_codex_v1_groups_of_every_checkout(tmp_path: Path) -> None:
    """Fails when a linked worktree's task group is left out, or numbered apart from the
    main checkout's, so that two checkouts of one project key different notes alike."""
    tree = Path("/work/acme-feature")
    _note(
        tmp_path,
        "MEMORY.md",
        _V1.format(project=PROJECT)
        + f"\n# Task Group: acme server\napplies_to: cwd={tree}\n\n## General tips\nTree.\n",
    )
    keys = sorted(e.key for e in ne.codex_entries(tmp_path, (PROJECT, tree), "s", "global"))
    assert keys == [
        "native/codex/s/MEMORY#acme-server-2/reusable-knowledge",
        "native/codex/s/MEMORY#acme-server-3/general-tips",
        "native/codex/s/MEMORY#acme-server/failures-and-how-to-do-differently",
        "native/codex/s/MEMORY#acme-server/reusable-knowledge",
        "native/codex/s/MEMORY#acme-server/user-preferences",
    ]


def test_symlinked_codex_file_is_timed_by_its_target(tmp_path: Path) -> None:
    """Fails when a symlinked Codex file's last change is the link's own: an off span
    that began after the link was made but before the target's last edit would not
    skip the text."""
    t1 = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
    target = _note(tmp_path / "dotfiles", "memory_summary.md", "v1\n## General Tips\nx\n", t1)
    link = tmp_path / "codex" / "memory_summary.md"
    link.parent.mkdir()
    link.symlink_to(target)
    os.utime(link, (T0.timestamp(), T0.timestamp()), follow_symlinks=False)
    (entry,) = ne.codex_entries(link.parent, CHECKOUTS, "s", "global")
    assert (entry.value, entry.written_at) == ("x", t1)


def test_unknown_codex_format_is_skipped(tmp_path: Path) -> None:
    """Fails when a Codex file in a format this reader does not know is read as no notes
    (which would list its imported rows as removed) instead of one named skip."""
    _note(tmp_path, "memory_summary.md", "v2\n## General Tips\nx\n")
    _note(tmp_path, "MEMORY.md", "## Reusable knowledge\nno task group\n")
    got = _by_key(ne.codex_entries(tmp_path, CHECKOUTS, "s", "global"))
    assert {k: e.skip for k, e in got.items()} == {
        "native/codex/global/memory_summary": ne.UNKNOWN_FORMAT,
        "native/codex/s/MEMORY": ne.UNKNOWN_FORMAT,
    }
    assert ne.codex_entries(tmp_path / "missing", CHECKOUTS, "s", "global") == []


def test_keys_stable_and_at_most_200(tmp_path: Path) -> None:
    """Fails when a key depends on the note's text, or a long name makes a key longer
    than memory_key allows."""
    long_name = "a" * 300
    key = ne.entry_key("claude-code", "0123456789", long_name)
    assert len(key) == 200
    assert re.fullmatch(r"native/claude-code/0123456789/a+-[0-9a-f]{8}", key)
    assert ne.entry_key("claude-code", "0123456789", long_name) == key
    other = ne.entry_key("claude-code", "0123456789", "a" * 299 + "b")
    assert other != key and len(other) == 200
    short = ne.entry_key("codex", "global", "memory_summary", ("user-profile",))
    assert short == "native/codex/global/memory_summary#user-profile"

    path = _note(tmp_path, "Project Notes.md", "---\ntype: project\n---\nfirst\n")
    (first,) = ne.claude_entries(tmp_path, "s")
    path.write_text("---\ntype: reference\n---\nsecond\n", encoding="utf-8")
    (second,) = ne.claude_entries(tmp_path, "s")
    assert first.key == second.key == "native/claude-code/s/project-notes"
    assert ne.slug("x" * 100) == "x" * 60
    assert ne.slug("¿¡!") == "x"


def test_slug_collisions_get_suffixes(tmp_path: Path) -> None:
    _note(tmp_path, "A b.md", "one\n")
    _note(tmp_path, "a-b.md", "two\n")
    _note(tmp_path, "a_b.md", "three\n")
    # Its own slug is the suffix a repeat of `a-b` would take first.
    _note(tmp_path, "a-b-2.md", "four\n")
    got = {e.rel: e.key for e in ne.claude_entries(tmp_path, "s")}
    assert got == {
        "A b.md": "native/claude-code/s/a-b",
        "a-b-2.md": "native/claude-code/s/a-b-2",
        "a-b.md": "native/claude-code/s/a-b-3",
        "a_b.md": "native/claude-code/s/a-b-4",
    }
    _note(tmp_path / "codex", "memory_summary.md", "v1\n## Tips\none\n## tips\ntwo\n")
    keys = [e.key for e in ne.codex_entries(tmp_path / "codex", CHECKOUTS, "s", "global")]
    assert keys == [
        "native/codex/global/memory_summary#tips",
        "native/codex/global/memory_summary#tips-2",
    ]


def test_unreadable_note_is_skipped_by_name(tmp_path: Path) -> None:
    _note(tmp_path, "bad.md", "x")
    (tmp_path / "bad.md").write_bytes(b"\xff\xfe not utf-8")
    (entry,) = ne.claude_entries(tmp_path, "s")
    assert (entry.key, entry.skip) == ("native/claude-code/s/bad", ne.UNREADABLE)
