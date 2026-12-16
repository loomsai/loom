"""GitHub Copilot CLI sessions: `$COPILOT_HOME/session-state/<id>/events.jsonl` (default
`~/.copilot`) and the flat `session-state/<id>.jsonl` of older builds, read only.

Each line is one event. A `session.snapshot_rewind` removes the events it names, or the
event it rewinds to and every later one. A subagent's events, checkpoint replays and
ephemeral events are not the person's conversation.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import replace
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

UNKNOWN = "unknown Copilot CLI session format"
_MESSAGES = ("user.message", "assistant.message")
# A user message the person did not type: an agent's, or an autopilot step. A `source`
# other than the user's names an injected prompt (a skill's, an agent's).
_NOT_TYPED = ("agentAuthored", "isAutopilotContinuation")


def _data(event: dict[str, Any]) -> dict[str, Any]:
    data = event.get("data")
    return data if isinstance(data, dict) else {}


def _own(event: dict[str, Any]) -> bool:
    return not (event.get("agentId") or event.get("checkpoint") or event.get("ephemeral"))


def _replay(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The events left after every rewind of the session's own, in order. Events of
    others stay in place until the turns are read, so a rewind can name one."""
    events: list[dict[str, Any]] = []
    for rec in records:
        if rec.get("type") != "session.snapshot_rewind":
            events.append(rec)
            continue
        if not _own(rec):
            continue
        data = _data(rec)
        named = data.get("eventIds")
        if isinstance(named, list):
            gone = {str(i) for i in named}
            events = [e for e in events if str(e.get("id")) not in gone]
            continue
        ids = [e.get("id") for e in events]
        target = data.get("upToEventId")
        if target is not None and target in ids:
            del events[ids.index(target) :]
    return events


def _typed(data: dict[str, Any]) -> bool:
    return not any(data.get(flag) for flag in _NOT_TYPED) and data.get("source") in (
        None,
        "",
        "user",
    )


def _turns(events: list[dict[str, Any]]) -> list[SessionTurn]:
    """User messages the person typed, and assistant messages with their chunks joined in
    `chunkIndex` order at the place of the first chunk."""
    found: list[tuple[SessionTurn, list[tuple[int, str]]]] = []
    chunks: dict[str, list[tuple[int, str]]] = {}
    for event in events:
        kind, data = event.get("type"), _data(event)
        text = data.get("content")
        if kind not in _MESSAGES or not isinstance(text, str):
            continue
        mid = data.get("messageId")
        native = str(mid if isinstance(mid, str) and mid else event.get("id") or "")
        ts = str(event.get("timestamp") or "")
        if kind == "user.message":
            if _typed(data):
                found.append((SessionTurn("user", text.strip(), ts, native), []))
            continue
        index = data.get("chunkIndex")
        piece = (index if isinstance(index, int) else 0, text)
        if native in chunks:
            chunks[native].append(piece)
            continue
        pieces = [piece]
        if native:  # an answer with no id is a turn of its own
            chunks[native] = pieces
        found.append((SessionTurn("assistant", "", ts, native), pieces))
    out = []
    for turn, pieces in found:
        if pieces:
            text = "".join(p for _, p in sorted(pieces, key=lambda p: p[0]))
            turn = replace(turn, content=text.strip())
        if turn.content:
            out.append(turn)
    return out


def parse_copilot_file(path: Path) -> tuple[SessionInfo, list[SessionTurn]] | str | None:
    """The session and its turns; the skip reason for a file in an unknown format; None
    for a session with no turn."""
    events = [e for e in _replay(_read_jsonl_records(path)) if _own(e)]
    start = next((_data(e) for e in events if e.get("type") == "session.start"), None)
    if start is None and not any(e.get("type") in _MESSAGES for e in events):
        return UNKNOWN
    turns = _turns(events)
    if not turns:
        return None
    start = start or {}
    context = start.get("context")
    where = context if isinstance(context, dict) else {}
    named = (where.get("cwd"), where.get("gitRoot"))
    project = next((v for v in named if isinstance(v, str) and v), "")
    sid = start.get("sessionId")
    if not isinstance(sid, str) or not sid:
        sid = path.parent.name if path.name == "events.jsonl" else path.stem
    first_ts, last_ts = ts_bounds(turns, str(start.get("startTime") or ""))
    info = SessionInfo(
        client=CLIENT_ID,
        session_id=sid,
        project=project,
        path=path,
        size_bytes=path.stat().st_size,
        first_ts=first_ts,
        last_ts=last_ts,
    )
    return info, turns


def scan(ctx: ScanContext) -> Iterator[SessionInfo]:
    base = ctx.env.get("COPILOT_HOME", "").strip()
    state = (Path(base).expanduser() if base else ctx.home / ".copilot") / "session-state"
    files = sorted(state.glob("*/events.jsonl")) + sorted(state.glob("*.jsonl"))
    for path in files:
        parsed = guarded(ctx, path, LABEL, partial(parse_copilot_file, path))
        if isinstance(parsed, str):
            ctx.skipped.append(Skipped(path, parsed))
        elif parsed is not None:
            yield parsed[0]


def turns(info: SessionInfo, ctx: ScanContext) -> list[SessionTurn]:
    parsed = parse_copilot_file(info.path)
    return parsed[1] if isinstance(parsed, tuple) else []


CLIENT_ID = "copilot-cli"
LABEL = "Copilot CLI"
CLIENT = TranscriptClient(id=CLIENT_ID, label=LABEL, plugin=False, scan=scan, turns=turns)
