"""Gemini CLI chats: `~/.gemini/tmp/<project>/chats/session-*.json(l)`, read only.

A `.json` file is one conversation record. A `.jsonl` file is a log replayed in order:
a message line upserts by `id`, `$rewindTo` drops a message and everything after it,
`$patch` edits, removes or reorders messages, `$set` and a header line merge metadata.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from functools import partial
from pathlib import Path
from typing import Any

from server.cli._transcripts.model import (
    ScanContext,
    SessionInfo,
    SessionTurn,
    Skipped,
    TranscriptClient,
    _read_jsonl_records,
    guarded,
    ts_bounds,
)

UNKNOWN = "unknown Gemini CLI session format"
# A user line the CLI handles itself (a command, help) or wraps context in.
_NOT_A_PROMPT = ("/", "?", "<session_context>", "<hook_context>")
_PATCH_KEYS = frozenset({"id", "updates", "removeIds", "orderIds"})


def _messages(raw: object) -> dict[str, dict[str, Any]]:
    items = raw if isinstance(raw, list) else []
    return {
        str(m["id"]) if isinstance(m.get("id"), str) else f"#{i}": m
        for i, m in enumerate(items)
        if isinstance(m, dict)
    }


def _merge_header(header: dict[str, Any], rec: dict[str, Any]) -> dict[str, dict[str, Any]] | None:
    header.update((k, v) for k, v in rec.items() if k != "messages")
    return _messages(rec["messages"]) if isinstance(rec.get("messages"), list) else None


def _ids(patch: dict[str, Any], name: str) -> list[str]:
    raw = patch.get(name)
    return [str(i) for i in raw] if isinstance(raw, list) else []


def _patch(msgs: dict[str, dict[str, Any]], patch: dict[str, Any]) -> None:
    raw = patch.get("updates")
    updates = raw if isinstance(raw, list) else []
    for change in (patch, *(u for u in updates if isinstance(u, dict))):
        mid = change.get("id")
        if isinstance(mid, str) and mid in msgs:
            fields = {k: v for k, v in change.items() if k not in _PATCH_KEYS}
            msgs[mid] = {**msgs[mid], **fields}
    for mid in _ids(patch, "removeIds"):
        msgs.pop(mid, None)
    for mid in _ids(patch, "orderIds"):
        if mid in msgs:
            msgs[mid] = msgs.pop(mid)


def _replay(path: Path) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    header: dict[str, Any] = {}
    msgs: dict[str, dict[str, Any]] = {}
    for rec in _read_jsonl_records(path):
        if "$rewindTo" in rec:
            keys = list(msgs)
            target = str(rec["$rewindTo"])
            for key in keys[keys.index(target) :] if target in msgs else keys:
                del msgs[key]
        elif isinstance(rec.get("$patch"), dict):
            _patch(msgs, rec["$patch"])
        elif isinstance(rec.get("id"), str):
            msgs[rec["id"]] = rec
        elif isinstance(rec.get("$set"), dict):
            msgs = _merge_header(header, rec["$set"]) or msgs
        elif isinstance(rec.get("sessionId"), str) and isinstance(rec.get("projectHash"), str):
            msgs = _merge_header(header, rec) or msgs
    return header, msgs


def _load(path: Path) -> tuple[dict[str, Any], dict[str, dict[str, Any]]] | None:
    """The header and the messages in order; None when the file is no Gemini CLI chat."""
    if path.suffix == ".jsonl":
        header, msgs = _replay(path)
    else:
        data = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(data, dict) or not isinstance(data.get("messages"), list):
            return None
        header = {}
        msgs = _merge_header(header, data) or {}
    if not isinstance(header.get("sessionId"), str) or not isinstance(
        header.get("projectHash"), str
    ):
        return None
    return header, msgs


def _text(content: object) -> str:
    """The text of a message's content: a string, or its text parts without thoughts."""
    if isinstance(content, str):
        return content.strip()
    parts = content if isinstance(content, list) else [content]
    out = []
    for part in parts:
        if isinstance(part, str):
            out.append(part)
        elif isinstance(part, dict) and part.get("thought") is not True:
            text = part.get("text")
            if isinstance(text, str):
                out.append(text)
    return "".join(out).strip()


def _turns(msgs: dict[str, dict[str, Any]]) -> list[SessionTurn]:
    out = []
    for m in msgs.values():
        if m.get("type") == "user":
            role, text = "user", _text(m.get("displayContent")) or _text(m.get("content"))
            if text.startswith(_NOT_A_PROMPT):
                continue
        elif m.get("type") == "gemini":
            role, text = "assistant", _text(m.get("content"))
        else:  # info, error, warning
            continue
        if text:
            mid = m.get("id")
            ts = str(m.get("timestamp") or "")
            out.append(SessionTurn(role, text, ts, mid if isinstance(mid, str) else ""))
    return out


def _registry(root: Path) -> dict[str, str]:
    """Project folder name -> project root, from `projects.json` (path -> name)."""
    try:
        data = json.loads((root / "projects.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    projects = data.get("projects", data) if isinstance(data, dict) else {}
    if not isinstance(projects, dict):
        return {}
    return {str(name): str(p) for p, name in projects.items() if isinstance(name, str)}


def _project(folder: Path, registry: dict[str, str]) -> str:
    try:
        named = (folder / ".project_root").read_text(encoding="utf-8").strip()
    except OSError:
        named = ""
    return named or registry.get(folder.name, "")


def parse_gemini_file(
    path: Path, registry: dict[str, str] | None = None
) -> tuple[SessionInfo, list[SessionTurn]] | str | None:
    """The session and its turns; the skip reason for a file in an unknown format; None
    for a subagent's chat or one with no turn."""
    loaded = _load(path)
    if loaded is None:
        return UNKNOWN
    header, msgs = loaded
    if header.get("kind") == "subagent":
        return None
    turns = _turns(msgs)
    if not turns:
        return None
    folder = path.parent.parent
    if registry is None:
        registry = _registry(folder.parent.parent)
    first_ts, last_ts = ts_bounds(
        turns, str(header.get("startTime") or ""), str(header.get("lastUpdated") or "")
    )
    info = SessionInfo(
        client=CLIENT_ID,
        session_id=header["sessionId"],
        project=_project(folder, registry),
        path=path,
        size_bytes=path.stat().st_size,
        first_ts=first_ts,
        last_ts=last_ts,
        project_hash=header["projectHash"],
    )
    return info, turns


def _roots(ctx: ScanContext) -> list[Path]:
    base = ctx.env.get("GEMINI_CLI_HOME", "").strip()
    roots = [(Path(base).expanduser() if base else ctx.home) / ".gemini"]
    roots.append(ctx.home / ".cache" / ".gemini")
    return list(dict.fromkeys(roots))


def scan(ctx: ScanContext) -> Iterator[SessionInfo]:
    for root in _roots(ctx):
        if not (root / "tmp").is_dir():
            continue
        registry = _registry(root)
        files = sorted(root.glob("tmp/*/chats/session-*.json"))
        files += sorted(root.glob("tmp/*/chats/session-*.jsonl"))
        for path in files:
            parsed = guarded(ctx, path, LABEL, partial(parse_gemini_file, path, registry))
            if isinstance(parsed, str):
                ctx.skipped.append(Skipped(path, parsed))
            elif parsed is not None:
                yield parsed[0]


def turns(info: SessionInfo, ctx: ScanContext) -> list[SessionTurn]:
    parsed = parse_gemini_file(info.path)
    return parsed[1] if isinstance(parsed, tuple) else []


CLIENT_ID = "gemini"
LABEL = "Gemini CLI"
CLIENT = TranscriptClient(id=CLIENT_ID, label=LABEL, plugin=False, scan=scan, turns=turns)
