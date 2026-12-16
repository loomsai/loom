"""Read-only discovery and parsing of the session transcripts coding tools keep on this
machine: one `TranscriptClient` per tool, registered in `CLIENTS`."""

from __future__ import annotations

import hashlib
import os
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path

from server.cli._transcripts import (
    claude_code,
    codex,
    copilot_cli,
    cursor,
    gemini,
    opencode,
    vscode_copilot,
)
from server.cli._transcripts.model import (
    ScanContext,
    SessionInfo,
    SessionTurn,
    Skipped,
    TranscriptClient,
    _read_jsonl_records,
    session_sort_key,
)

CLIENTS: tuple[TranscriptClient, ...] = (
    claude_code.CLIENT,
    codex.CLIENT,
    gemini.CLIENT,
    opencode.CLIENT,
    vscode_copilot.CLIENT,
    copilot_cli.CLIENT,
    cursor.CLIENT,
)
CLIENT_IDS: tuple[str, ...] = tuple(c.id for c in CLIENTS)
_BY_ID = {c.id: c for c in CLIENTS}


@dataclass(frozen=True)
class ProjectSummary:
    project: str  # "" unknown
    sessions: tuple[SessionInfo, ...]  # newest first


def client(client_id: str) -> TranscriptClient:
    return _BY_ID[client_id]


def scan_sessions(ctx: ScanContext, clients: Sequence[str] = ()) -> list[SessionInfo]:
    """Every session of `clients` (all when empty), one per (client, session id): the
    copy with the later last turn, then the larger. Newest first."""
    best: dict[tuple[str, str], SessionInfo] = {}
    for c in CLIENTS:
        if clients and c.id not in clients:
            continue
        found = 0
        try:
            for info in c.scan(ctx):
                found += 1
                ctx.show(f"scanning {c.label} sessions… {found} found")
                key = (info.client, info.session_id)
                held = best.get(key)
                if held is None or (session_sort_key(info), info.size_bytes) > (
                    session_sort_key(held),
                    held.size_bytes,
                ):
                    best[key] = info
        except (OSError, sqlite3.Error, ValueError) as e:
            # A root the client cannot stat (a folder this user cannot enter) ends only
            # that client's scan; what it found before stays.
            where = Path(str(getattr(e, "filename", None) or c.label))
            ctx.skipped.append(Skipped(where, f"cannot read: {type(e).__name__}"))
    return sorted(best.values(), key=session_sort_key, reverse=True)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _norm(path: str | Path) -> str:
    return os.path.normcase(str(Path(path).expanduser().resolve()))


def _under(project: str, root: str) -> bool:
    # A project that is no absolute path (a remote window's URI) is on no local checkout:
    # resolving it would place it under the current directory.
    if not Path(project).expanduser().is_absolute():
        return False
    p = _norm(project)
    return p == root or p.startswith(root.rstrip(os.sep) + os.sep)


def select_sessions(
    sessions: Sequence[SessionInfo], *, projects: Sequence[str] = (), under: Path | None = None
) -> list[SessionInfo]:
    """The sessions of the named projects (a path or a folder name; a Gemini CLI chat
    whose project is known only by its hash matches the hash of the named path), or of
    the checkout at `under` and its subfolders."""
    if projects:
        wanted = {p.strip() for p in projects if p.strip()}
        hashes = {_sha256(w) for w in wanted} | {_sha256(str(Path(w).resolve())) for w in wanted}
        return [
            s
            for s in sessions
            if (s.project and (s.project in wanted or Path(s.project).name in wanted))
            or (not s.project and s.project_hash in hashes)
        ]
    if under is None:
        return list(sessions)
    root = _norm(under)
    root_hash = _sha256(str(under))
    return [
        s
        for s in sessions
        if (s.project and _under(s.project, root))
        or (not s.project and s.project_hash == root_hash)
    ]


def summarize(sessions: Sequence[SessionInfo]) -> list[ProjectSummary]:
    """The sessions grouped by project, the project of the newest session first."""
    grouped: dict[str, list[SessionInfo]] = {}
    for s in sessions:
        grouped.setdefault(s.project, []).append(s)
    return [ProjectSummary(project, tuple(group)) for project, group in grouped.items()]


def parse_jsonl_file(path: Path) -> tuple[SessionInfo, list[SessionTurn]] | None:
    """A Claude Code or Codex `.jsonl` transcript, its format detected from its records."""
    for rec in _read_jsonl_records(path)[:20]:
        rec_type = rec.get("type")
        if rec_type in {"session_meta", "response_item"} and isinstance(rec.get("payload"), dict):
            return codex.parse_codex_jsonl(path)
        if rec_type in {"user", "assistant"} and isinstance(rec.get("message"), dict):
            return claude_code.parse_claude_jsonl(path)
    return claude_code.parse_claude_jsonl(path) or codex.parse_codex_jsonl(path)


def checkout_root(cwd: Path) -> Path:
    """The nearest folder at or above `cwd` holding `.git` (a folder, or a file in a
    linked worktree), else `cwd`."""
    for folder in (cwd, *cwd.parents):
        if (folder / ".git").exists():
            return folder
    return cwd
