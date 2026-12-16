"""Claude Code auto memory notes and Codex memories as entries to import into Loom.

One entry per Claude Code topic file, and one per section of a Codex memory file, each
under a key that a later import of the same note finds again: the client, the project
scope, the file and the heading, never the text. Reads the folder only; nothing here
writes a file or calls a server.
"""

from __future__ import annotations

import hashlib
import os
import re
import sys
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, Final

import yaml

from server.cli.native_memory import _files
from server.memory.domain.okf_bundle import split_frontmatter

# not a setting: a longer note is not one fact; the person splits it
MAX_VALUE_CHARS: Final = 16_000
# not a setting: memory_key's own bound
_KEY_CHARS: Final = 200
TOO_LONG = f"longer than {MAX_VALUE_CHARS:,} characters"
UNKNOWN_FORMAT = "unknown format"
UNREADABLE = "could not be read"
# Native types that hold how the person likes to work.
_PREFERENCE_TYPES: Final = frozenset({"user", "feedback", "profile", "preferences"})
# Codex headings and the native type each section imports as; `personal` marks the
# sections about the person rather than the work.
_CODEX_SECTIONS: Final = {
    "user profile": ("profile", True),
    "user preferences": ("preferences", True),
    "general tips": ("tips", False),
    "reusable knowledge": ("knowledge", False),
    "failures and how to do differently": ("failures", False),
}
_SUMMARY_SKIPPED: Final = "what's in memory"
_GROUP_HEAD = re.compile(r"^# Task Group:\s*(.*?)\s*$")
_APPLIES_TO = re.compile(r"^applies_to:\s*cwd=([^;]*)", re.IGNORECASE)


@dataclass(frozen=True)
class NativeEntry:
    key: str
    rel: str  # the file, relative to the memory folder
    value: str
    native_type: str
    memory_type: str
    personal: bool  # about the person: imported only where they alone read it
    origin_session: str  # the session that created the note; "" when unknown
    written_at: datetime | None  # the note's last change
    skip: str = ""  # non-empty: why it is not imported
    project: bool = True  # about this project; False for Codex's summary of all projects


def slug(text: str, limit: int = 60) -> str:
    """A key segment: lowercase ASCII letters and digits, other runs folded to `-`."""
    s = re.sub(r"[^a-z0-9]+", "-", text.casefold()).strip("-")[:limit].strip("-")
    return s or "x"


def entry_key(client: str, scope: str, stem: str, section: tuple[str, ...] = ()) -> str:
    """`native/<client>/<scope>/<stem>[#<section>/…]`, at most 200 characters: a longer
    key keeps its start and ends with 8 hex of the whole key's sha256."""
    key = f"native/{client}/{scope}/{stem}" + ("#" + "/".join(section) if section else "")
    if len(key) <= _KEY_CHARS:
        return key
    return key[: _KEY_CHARS - 9] + "-" + hashlib.sha256(key.encode()).hexdigest()[:8]


def _unique(names: Iterable[str]) -> list[str]:
    """Each slug once, in order: a repeat takes the first free `-2`, `-3`, …, free of
    another name's own slug too (`a b`, `a-b-2`, `a-b` → `a-b`, `a-b-2`, `a-b-3`)."""
    used: set[str] = set()
    out = []
    for name in names:
        cand = base = slug(name)
        n = 1
        while cand in used:
            n += 1
            cand = f"{base}-{n}"
        used.add(cand)
        out.append(cand)
    return out


def _mtime(path: Path) -> datetime:
    # The file read, through a symlink too: the link's own time says nothing of the text.
    return datetime.fromtimestamp(path.stat().st_mtime_ns // 1_000_000 / 1000, tz=UTC)


def _when(value: Any) -> datetime | None:
    """A frontmatter time (YAML reads an unquoted one as a datetime); naive is UTC."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    return None


def _memory_type(native_type: str) -> str:
    return "preference" if native_type in _PREFERENCE_TYPES else "semantic"


def _read(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _skipped(key: str, rel: str, why: str, written_at: datetime | None) -> NativeEntry:
    return NativeEntry(key, rel, "", "", "semantic", False, "", written_at, skip=why)


def _claude_entry(folder: Path, rel: str, key: str, mtime_ms: int) -> NativeEntry | None:
    """One topic file; None when it holds nothing to import."""
    written_at = datetime.fromtimestamp(mtime_ms / 1000, tz=UTC)
    text = _read(folder / rel)
    if text is None:
        return _skipped(key, rel, UNREADABLE, written_at)
    front, body, found = split_frontmatter(text)
    try:
        meta = yaml.safe_load(front) if found else {}
    # A date-shaped scalar that is no date (`2024-02-30`) raises ValueError, deep nesting
    # RecursionError: either is a note the import cannot read, never the run's end.
    except (yaml.YAMLError, ValueError, RecursionError):
        return _skipped(key, rel, UNKNOWN_FORMAT, written_at)
    meta = meta if isinstance(meta, dict) else {}
    nested = meta.get("metadata")
    nested = nested if isinstance(nested, dict) else {}
    kind = meta.get("type") or nested.get("type")
    native_type = slug(kind) if isinstance(kind, str) and kind.strip() else ""
    description = meta.get("description")
    head = description.strip() if isinstance(description, str) else ""
    value = "\n\n".join(p for p in (head, body.strip()) if p)
    if not value:
        return None
    # The later of the two: a stale `modified` never hides an edit.
    modified = _when(nested.get("modified"))
    if modified is not None and modified > written_at:
        written_at = modified
    origin = nested.get("originSessionId")
    return NativeEntry(
        key=key,
        rel=rel,
        value=value,
        native_type=native_type,
        memory_type=_memory_type(native_type),
        personal=native_type == "user",
        origin_session=origin.strip() if isinstance(origin, str) else "",
        written_at=written_at,
        skip=TOO_LONG if len(value) > MAX_VALUE_CHARS else "",
    )


def claude_entries(folder: Path, scope: str) -> list[NativeEntry]:
    """One entry per Claude Code topic file (every top-level note but the MEMORY.md
    index), keyed `native/claude-code/<scope>/<file stem>`."""
    files = _files(folder, "", sys.maxsize)
    stems = _unique(rel.removesuffix(".md") for rel, _, _ in files)
    out = []
    for (rel, mtime_ms, _), stem in zip(files, stems, strict=True):
        entry = _claude_entry(folder, rel, entry_key("claude-code", scope, stem), mtime_ms)
        if entry is not None:
            out.append(entry)
    return out


def _sections(lines: list[str], level: str) -> list[tuple[str, list[str]]]:
    """The `level` headings of `lines` (`## `), each with the lines under it."""
    out: list[tuple[str, list[str]]] = []
    for line in lines:
        if line.startswith(level):
            out.append((line[len(level) :].strip(), []))
        elif out:
            out[-1][1].append(line)
    return out


def _section_entries(
    sections: list[tuple[str, list[str]]],
    *,
    scope: str,
    stem: str,
    group: tuple[str, ...],
    rel: str,
    written_at: datetime,
    known_only: bool,
) -> list[NativeEntry]:
    """One entry per section with text, keyed `native/codex/<scope>/<stem>#<group>/<part>`;
    `known_only` keeps only the sections `_CODEX_SECTIONS` names."""
    picked = [
        (heading, body)
        for heading, body in sections
        if heading.casefold() != _SUMMARY_SKIPPED
        and (not known_only or heading.casefold() in _CODEX_SECTIONS)
    ]
    out = []
    for (heading, body), part in zip(picked, _unique(h for h, _ in picked), strict=True):
        value = "\n".join(body).strip()
        if not value:
            continue
        native_type, personal = _CODEX_SECTIONS.get(heading.casefold(), (slug(heading), False))
        out.append(
            NativeEntry(
                key=entry_key("codex", scope, stem, (*group, part)),
                rel=rel,
                value=value,
                native_type=native_type,
                memory_type=_memory_type(native_type),
                personal=personal,
                origin_session="",
                written_at=written_at,
                skip=TOO_LONG if len(value) > MAX_VALUE_CHARS else "",
                project=bool(group),  # a task group is one project's; the summary is all
            )
        )
    return out


def _codex_file(folder: Path, rel: str, key: str) -> tuple[str, datetime] | NativeEntry | None:
    """A Codex memory file's text and last change; a skip when it cannot be read; None
    when it does not exist."""
    path = folder / rel
    try:
        written_at = _mtime(path)
    except FileNotFoundError:
        return None
    except OSError:
        return _skipped(key, rel, UNREADABLE, None)
    text = _read(path) if path.is_file() else None
    return _skipped(key, rel, UNREADABLE, written_at) if text is None else (text, written_at)


def _summary_entries(folder: Path, scope: str) -> list[NativeEntry]:
    """`memory_summary.md`: one entry per `## ` section, for all projects."""
    rel = "memory_summary.md"
    stem = entry_key("codex", scope, "memory_summary")
    got = _codex_file(folder, rel, stem)
    if not isinstance(got, tuple):
        return [] if got is None else [got]
    text, written_at = got
    lines = text.splitlines()
    if not lines or lines[0].strip() != "v1":
        return [_skipped(stem, rel, UNKNOWN_FORMAT, written_at)]
    return _section_entries(
        _sections(lines[1:], "## "),
        scope=scope,
        stem="memory_summary",
        group=(),
        rel=rel,
        written_at=written_at,
        known_only=False,
    )


def _applies_to(lines: list[str]) -> str:
    """A task group's `applies_to: cwd=…`; "" when it names none."""
    return next((m.group(1) for line in lines if (m := _APPLIES_TO.match(line.strip()))), "")


def _under(cwd: str, roots: Sequence[Path]) -> bool:
    if not cwd.strip():
        return False
    path = Path(os.path.normpath(cwd.strip()))
    return path.is_absolute() and any(path == r or r in path.parents for r in roots)


def _memory_entries(folder: Path, roots: Sequence[Path], scope: str) -> list[NativeEntry]:
    """`MEMORY.md`: the task groups that apply to a directory under one of `roots`, one
    entry per section of what was learned (its `## Task` logs are not)."""
    rel = "MEMORY.md"
    stem = entry_key("codex", scope, "MEMORY")
    got = _codex_file(folder, rel, stem)
    if not isinstance(got, tuple):
        return [] if got is None else [got]
    text, written_at = got
    groups: list[tuple[str, list[str]]] = []
    for line in text.splitlines():
        if m := _GROUP_HEAD.match(line):
            groups.append((m.group(1), []))
        elif groups:
            groups[-1][1].append(line)
    if not groups:
        return [_skipped(stem, rel, UNKNOWN_FORMAT, written_at)]
    roots = [Path(os.path.normpath(r)) for r in roots]
    # Numbered among this project's groups only: another project's never shift its keys,
    # and every checkout of the project, passing the same roots, numbers them alike.
    mine = [(name, lines) for name, lines in groups if _under(_applies_to(lines), roots)]
    out = []
    for (_, lines), part in zip(mine, _unique(name for name, _ in mine), strict=True):
        out += _section_entries(
            _sections(lines, "## "),
            scope=scope,
            stem="MEMORY",
            group=(part,),
            rel=rel,
            written_at=written_at,
            known_only=True,
        )
    return out


def codex_entries(
    folder: Path, roots: Sequence[Path], scope: str, summary_scope: str
) -> list[NativeEntry]:
    """Codex's memories: `memory_summary.md` sections (all projects, keyed under
    `summary_scope`) and the `MEMORY.md` task groups of the project whose checkouts are
    `roots` (keyed under `scope`). The per-rollout files are not imported."""
    return _summary_entries(folder, summary_scope) + _memory_entries(folder, roots, scope)
