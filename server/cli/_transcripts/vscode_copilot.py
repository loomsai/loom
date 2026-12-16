"""GitHub Copilot chat sessions in VS Code: `User/workspaceStorage/<id>/chatSessions/` and
`User/globalStorage/emptyWindowChatSessions/` of `Code` and `Code - Insiders`, read only.

A `.json` file is one session record (versions 1 to 3). A `.jsonl` file is a mutation log
replayed in order: the first line holds the whole state, then each line sets, pushes to
(after cutting an array to `i` items) or deletes the value at a path.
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
    iso_from_ms,
    ts_bounds,
)
from server.cli._transcripts.vscode_layout import path_of, user_dir, workspace_folder

UNKNOWN = "unknown VS Code chat session format"
_PRODUCTS = ("Code", "Code - Insiders")
_VERSIONS = (1, 2, 3)
# A request the chat hides or drops from its own transcript.
_HIDDEN = (
    "isHidden",
    "hiddenFromTranscript",
    "requestHiddenFromTranscript",
    "shouldBeRemovedOnSend",
)
_MISSING = object()  # a path that does not resolve


def _child(node: Any, key: object) -> Any:
    if isinstance(node, dict) and isinstance(key, str):
        return node.get(key, _MISSING)
    if isinstance(node, list) and isinstance(key, int) and 0 <= key < len(node):
        return node[key]
    return _MISSING


def _walk(node: Any, path: list[Any]) -> Any:
    for key in path:
        node = _child(node, key)
        if node is _MISSING:
            break
    return node


def _apply(state: Any, entry: dict[str, Any]) -> Any:
    """The state after one log line; `_MISSING` when its path does not resolve or its kind
    is unknown."""
    kind, path = entry.get("kind"), entry.get("k")
    if not isinstance(path, list):
        return _MISSING
    if kind == 1 and not path:
        return entry.get("v")
    if kind == 2:
        items = _walk(state, path)
        if not isinstance(items, list):
            return _MISSING
        cut = entry.get("i")
        if isinstance(cut, int) and cut >= 0:
            del items[cut:]
        pushed = entry.get("v")
        items.extend(pushed if isinstance(pushed, list) else [])
        return state
    parent = _walk(state, path[:-1]) if path else _MISSING
    key = path[-1] if path else None
    if isinstance(parent, dict) and isinstance(key, str):
        if kind == 1:
            parent[key] = entry.get("v")
        elif kind == 3:
            parent.pop(key, None)
        else:
            return _MISSING
        return state
    if isinstance(parent, list) and isinstance(key, int) and 0 <= key <= len(parent):
        if kind == 1:
            parent[key : key + 1] = [entry.get("v")]
        elif kind == 3 and key < len(parent):
            del parent[key]
        else:
            return _MISSING
        return state
    return _MISSING


def _load(path: Path) -> dict[str, Any] | None:
    """The session state; None when the file is no chat session this reader knows."""
    if path.suffix == ".jsonl":
        records = _read_jsonl_records(path)
        if not records or records[0].get("kind") != 0:
            return None
        state = records[0].get("v")
        for entry in records[1:]:
            state = _apply(state, entry)
            if state is _MISSING:
                return None
    else:
        state = json.loads(path.read_text(encoding="utf-8"))
    if (
        not isinstance(state, dict)
        or state.get("version") not in _VERSIONS
        or not isinstance(state.get("sessionId"), str)
        or not isinstance(state.get("requests"), list)
    ):
        return None
    return state


def _user_text(message: object) -> str:
    if isinstance(message, dict):
        message = message.get("text")
    return message.strip() if isinstance(message, str) else ""


def _response_text(response: object) -> str:
    """The markdown of a response: its parts without a `kind` (and `markdownContent`
    parts); thinking, tool calls, edits and references are left out."""
    parts = response if isinstance(response, list) else [response]
    out: list[object] = []
    for part in parts:
        if isinstance(part, str):
            out.append(part)
        elif isinstance(part, dict) and "kind" not in part:
            out.append(part.get("value"))
        elif isinstance(part, dict) and part.get("kind") == "markdownContent":
            content = part.get("content")
            out.append(content.get("value") if isinstance(content, dict) else None)
    return "".join(t for t in out if isinstance(t, str)).strip()


def _turns(requests: list[Any]) -> list[SessionTurn]:
    out = []
    for req in requests:
        if not isinstance(req, dict) or any(req.get(flag) for flag in _HIDDEN):
            continue
        rid = req.get("requestId")
        native = rid if isinstance(rid, str) else ""
        asked = iso_from_ms(req.get("timestamp"))
        text = _user_text(req.get("message"))
        if text:
            out.append(SessionTurn("user", text, asked, native))
        state = req.get("modelState")
        done = state.get("completedAt") if isinstance(state, dict) else None
        if isinstance(state, dict) and not done:
            continue  # a response still being written
        answer = _response_text(req.get("response"))
        if answer:
            answered = iso_from_ms(req.get("responseTimestamp")) or iso_from_ms(done) or asked
            out.append(SessionTurn("assistant", answer, answered, native))
    return out


def parse_vscode_file(path: Path) -> tuple[SessionInfo, list[SessionTurn]] | str | None:
    """The session and its turns; the skip reason for a file in an unknown format; None
    for a session with no turn."""
    state = _load(path)
    if state is None:
        return UNKNOWN
    turns = _turns(state["requests"])
    if not turns:
        return None
    project = path_of(state.get("workingDirectory"))
    if not project and path.parent.name == "chatSessions":
        project = workspace_folder(path.parent.parent)
    first_ts, last_ts = ts_bounds(turns, iso_from_ms(state.get("creationDate")))
    info = SessionInfo(
        client=CLIENT_ID,
        session_id=state["sessionId"],
        project=project,
        path=path,
        size_bytes=path.stat().st_size,
        first_ts=first_ts,
        last_ts=last_ts,
    )
    return info, turns


def _session_files(folder: Path) -> list[Path]:
    """The chat session files of one folder; a `.json` with a `.jsonl` beside it is the
    copy VS Code no longer reads."""
    logs = sorted(folder.glob("*.jsonl"))
    records = [p for p in sorted(folder.glob("*.json")) if not p.with_suffix(".jsonl").exists()]
    return [*logs, *records]


def scan(ctx: ScanContext) -> Iterator[SessionInfo]:
    for product in _PRODUCTS:
        user = user_dir(ctx, product)
        folders = sorted(user.glob("workspaceStorage/*/chatSessions"))
        folders.append(user / "globalStorage" / "emptyWindowChatSessions")
        for path in (p for folder in folders for p in _session_files(folder)):
            parsed = guarded(ctx, path, LABEL, partial(parse_vscode_file, path))
            if isinstance(parsed, str):
                ctx.skipped.append(Skipped(path, parsed))
            elif parsed is not None:
                yield parsed[0]


def turns(info: SessionInfo, ctx: ScanContext) -> list[SessionTurn]:
    parsed = parse_vscode_file(info.path)
    return parsed[1] if isinstance(parsed, tuple) else []


CLIENT_ID = "vscode"
LABEL = "VS Code chat"
CLIENT = TranscriptClient(id=CLIENT_ID, label=LABEL, plugin=False, scan=scan, turns=turns)
