"""Builders of the stores coding tools keep their sessions in, for import tests: each
writes what the tool writes, in `tmp_path`, with distinct increasing millisecond times.
No binary store is committed: SQLite stores are built with `sqlite3`."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import tempfile
from collections.abc import Collection, Sequence
from contextlib import closing
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.cli._transcripts.model import ScanContext
from server.cli._transcripts.vscode_layout import user_dir

Turns = Sequence[tuple[str, str]]  # (role, text)

_CLIENT_ENV = (
    "XDG_DATA_HOME",
    "XDG_CONFIG_HOME",
    "GEMINI_CLI_HOME",
    "COPILOT_HOME",
    "OPENCODE_DB",
    "CURSOR_CONFIG_DIR",
    "CODEX_HOME",
    "CLAUDE_CONFIG_DIR",
    "APPDATA",
    "TMPDIR",
    # what the run ledger's namespace and the token are resolved from
    "LOOM_NAMESPACE",
    "LOOM_PROJECT_SCOPE",
    "LOOM_PROJECT_NAME",
    "LOOM_AGENT",
    "LOOM_REPO_REMOTE",
    "LOOM_CONFIG_FILE",
    "LOOM_CAPTURE_REVIEW",
    "LOOM_API_KEY",
    "LOOM_API_KEY_FILE",
    "LOOM_PROFILE",
    "LOOM_CLIENT_ID",
    "LOOM_WORKLOAD_TOKEN",
    "LOOM_WORKLOAD_TOKEN_FILE",
)


def clean_client_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    """A private home and temp directory, with no client or Loom variable set."""
    for name in _CLIENT_ENV:
        monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    tmp = tmp_path / "tmp"
    tmp.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setattr(tempfile, "tempdir", str(tmp))
    return home


def times(n: int, start: datetime | None = None) -> list[datetime]:
    """`n` distinct increasing times, a second apart, from `start` (a day ago)."""
    first = (start or datetime.now(UTC) - timedelta(days=1)).replace(microsecond=0)
    return [first + timedelta(seconds=i) for i in range(n)]


def iso(dt: datetime) -> str:
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def ms(dt: datetime) -> int:
    return int(dt.timestamp() * 1000)


def _write_jsonl(path: Path, records: Sequence[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
    return path


def write_claude_session(
    home: Path,
    session_id: str,
    turns: Turns,
    *,
    cwd: str = "/work/app",
    start: datetime | None = None,
    config_dir: Path | None = None,
    meta: Collection[int] = (),
) -> Path:
    """`meta`: the indexes of the turns the client wrote itself (`isMeta`)."""
    root = (config_dir or home / ".claude") / "projects" / cwd.replace("/", "-")
    records = []
    parent = None
    for i, ((role, text), at) in enumerate(zip(turns, times(len(turns), start), strict=True)):
        uid = f"{session_id}-u{i}"
        content: Any = text if role == "user" else [{"type": "text", "text": text}]
        records.append(
            {
                "type": role,
                "uuid": uid,
                "parentUuid": parent,
                "sessionId": session_id,
                "cwd": cwd,
                "timestamp": iso(at),
                "message": {"role": role, "content": content},
                **({"isMeta": True} if i in meta else {}),
            }
        )
        parent = uid
    return _write_jsonl(root / f"{session_id}.jsonl", records)


def write_codex_session(
    home: Path,
    session_id: str,
    turns: Turns,
    *,
    cwd: str = "/work/app",
    start: datetime | None = None,
    codex_home: Path | None = None,
) -> Path:
    at = times(len(turns) + 1, start)
    root = (codex_home or home / ".codex") / "sessions" / "2026" / "12" / "01"
    records: list[dict[str, Any]] = [
        {"type": "session_meta", "timestamp": iso(at[0]), "payload": {"id": session_id, "cwd": cwd}}
    ]
    for (role, text), t in zip(turns, at[1:], strict=True):
        kind = "input_text" if role == "user" else "output_text"
        records.append(
            {
                "type": "response_item",
                "timestamp": iso(t),
                "payload": {
                    "type": "message",
                    "role": role,
                    "content": [{"type": kind, "text": text}],
                },
            }
        )
    return _write_jsonl(root / f"rollout-{session_id}.jsonl", records)


def project_hash(project: str) -> str:
    return hashlib.sha256(project.encode()).hexdigest()


def gemini_messages(turns: Turns, start: datetime | None = None) -> list[dict[str, Any]]:
    return [
        {
            "id": f"m{i}",
            "timestamp": iso(at),
            "type": "user" if role == "user" else "gemini",
            "content": text,
        }
        for i, ((role, text), at) in enumerate(zip(turns, times(len(turns), start), strict=True))
    ]


def write_gemini_json(
    root: Path,
    folder: str,
    session_id: str,
    messages: list[dict[str, Any]],
    *,
    project: str = "/work/app",
    **header: Any,
) -> Path:
    path = root / "tmp" / folder / "chats" / f"session-{session_id}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    stamps = [m["timestamp"] for m in messages if "timestamp" in m]
    data = {
        "sessionId": session_id,
        "projectHash": project_hash(project),
        "startTime": stamps[0] if stamps else "",
        "lastUpdated": stamps[-1] if stamps else "",
        "messages": messages,
        **header,
    }
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def write_gemini_jsonl(
    root: Path, folder: str, session_id: str, lines: Sequence[dict[str, Any]]
) -> Path:
    """A chat log: `lines` after a header line naming the session."""
    header = {"sessionId": session_id, "projectHash": project_hash("/work/app")}
    path = root / "tmp" / folder / "chats" / f"session-{session_id}.jsonl"
    return _write_jsonl(path, [header, *lines])


def write_gemini_registry(
    root: Path, folder: str, project: str, *, project_root_file: bool = True
) -> None:
    """Where Gemini CLI records which project a `tmp/<folder>` belongs to: the folder's
    `.project_root` file, and `projects.json` (path -> folder name)."""
    (root / "tmp" / folder).mkdir(parents=True, exist_ok=True)
    if project_root_file:
        (root / "tmp" / folder / ".project_root").write_text(project, encoding="utf-8")
    registry = root / "projects.json"
    data = json.loads(registry.read_text()) if registry.exists() else {"projects": {}}
    data["projects"][project] = folder
    registry.write_text(json.dumps(data), encoding="utf-8")


@dataclass
class OcMessage:
    id: str
    role: str
    text: str
    at: datetime
    completed: bool = True
    summary: bool = False


@dataclass
class OcSession:
    id: str
    directory: str
    messages: list[OcMessage] = field(default_factory=list)
    parent: str = ""


def oc_session(sid: str, turns: Turns, *, directory: str = "/work/app", **kw: Any) -> OcSession:
    at = times(len(turns), kw.pop("start", None))
    msgs = [
        OcMessage(f"{sid}-m{i}", role, text, t)
        for i, ((role, text), t) in enumerate(zip(turns, at, strict=True))
    ]
    return OcSession(sid, directory, msgs, **kw)


def _times_of(s: OcSession) -> tuple[int, int]:
    stamps = [ms(m.at) for m in s.messages] or [ms(datetime.now(UTC))]
    return stamps[0], stamps[-1]


def _v2(conn: sqlite3.Connection, sessions: Sequence[OcSession], parts: bool) -> None:
    conn.execute(
        "CREATE TABLE session_v2 (id TEXT PRIMARY KEY, directory TEXT, title TEXT,"
        " parent_id TEXT, time_created INTEGER, time_updated INTEGER)"
    )
    conn.execute(
        "CREATE TABLE session_message (id TEXT PRIMARY KEY, session_id TEXT, type TEXT,"
        " seq INTEGER, time_created INTEGER, data TEXT)"
    )
    if parts:
        conn.execute(
            "CREATE TABLE session_part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT,"
            " type TEXT, ordinal INTEGER, data TEXT)"
        )
    for s in sessions:
        conn.execute(
            "INSERT INTO session_v2 VALUES (?, ?, ?, ?, ?, ?)",
            (s.id, s.directory, "t", s.parent or None, *_times_of(s)),
        )
        for seq, m in enumerate(s.messages):
            data: dict[str, Any] = {"time": {"created": ms(m.at)}}
            if m.role == "user":
                data["text"] = m.text
            else:
                if m.completed:
                    data["time"]["completed"] = ms(m.at) + 500
                if not parts:
                    data["content"] = [{"type": "text", "text": m.text}]
            conn.execute(
                "INSERT INTO session_message VALUES (?, ?, ?, ?, ?, ?)",
                (m.id, s.id, m.role, seq, ms(m.at), json.dumps(data)),
            )
            if parts and m.role == "assistant":
                for ordinal, piece in enumerate(m.text.split("\n\n")):
                    conn.execute(
                        "INSERT INTO session_part VALUES (?, ?, ?, 'text', ?, ?)",
                        (f"{m.id}-p{ordinal}", m.id, s.id, ordinal, json.dumps({"text": piece})),
                    )


def _v1(conn: sqlite3.Connection, sessions: Sequence[OcSession]) -> None:
    conn.execute(
        "CREATE TABLE session (id TEXT PRIMARY KEY, directory TEXT, title TEXT,"
        " parent_id TEXT, time_created INTEGER, time_updated INTEGER)"
    )
    conn.execute(
        "CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER,"
        " data TEXT)"
    )
    conn.execute(
        "CREATE TABLE part (id TEXT PRIMARY KEY, message_id TEXT, session_id TEXT, data TEXT)"
    )
    for s in sessions:
        conn.execute(
            "INSERT INTO session VALUES (?, ?, ?, ?, ?, ?)",
            (s.id, s.directory, "t", s.parent or None, *_times_of(s)),
        )
        for m in s.messages:
            data = {"role": m.role, "time": {"created": ms(m.at)}, "summary": m.summary}
            conn.execute(
                "INSERT INTO message VALUES (?, ?, ?, ?)",
                (m.id, s.id, ms(m.at), json.dumps(data)),
            )
            conn.execute(
                "INSERT INTO part VALUES (?, ?, ?, ?)",
                (f"{m.id}-p", m.id, s.id, json.dumps({"type": "text", "text": m.text})),
            )


def write_opencode_db(
    path: Path,
    *,
    v1: Sequence[OcSession] = (),
    v2: Sequence[OcSession] = (),
    parts: bool = True,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    try:
        if v2:
            _v2(conn, v2, parts)
        if v1:
            _v1(conn, v1)
        conn.commit()
    finally:
        conn.close()
    return path


def write_opencode_tree(data_dir: Path, sessions: Sequence[OcSession]) -> None:
    """opencode's JSON storage: session/<project>/<id>.json, message/<id>/, part/<id>/."""
    storage = data_dir / "storage"
    for s in sessions:
        first, last = _times_of(s)
        info = {
            "id": s.id,
            "directory": s.directory,
            "parentID": s.parent or None,
            "time": {"created": first, "updated": last},
        }
        _write_json(storage / "session" / "proj" / f"{s.id}.json", info)
        for m in s.messages:
            message = {"id": m.id, "sessionID": s.id, "role": m.role, "time": {"created": ms(m.at)}}
            _write_json(storage / "message" / s.id / f"{m.id}.json", message)
            part = {"id": f"{m.id}-p", "messageID": m.id, "type": "text", "text": m.text}
            _write_json(storage / "part" / m.id / f"{m.id}-p.json", part)


def _write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding="utf-8")


def write_session_record(
    home: Path,
    session_id: str,
    *,
    spans: Sequence[tuple[int, int | None]] = (),
    ever_off: bool | None = None,
    inherited_before_ms: int = 0,
    **extra: Any,
) -> Path:
    """The plugin's session record (lib/session-lineage.mjs), as it writes it: a private
    file in a private folder."""
    from server.cli.client_state import session_record_path

    path = session_record_path(session_id, home=home)
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    record = {
        "v": 1,
        "session": session_id,
        "lineage": session_id.lower(),
        "parent": "",
        "client": "claude-code",
        "transcript": "",
        "started_ms": 0,
        "off": bool(spans and spans[-1][1] is None),
        "ever_off": bool(spans) if ever_off is None else ever_off,
        "spans": [list(s) for s in spans],
        "inherited_before_ms": inherited_before_ms,
        "no_recall": {"turn": "", "at_ms": 0},
        "carried": "",
        "closes": [],
        **extra,
    }
    path.write_text(json.dumps(record), encoding="utf-8")
    os.chmod(path, 0o600)
    return path


# ---- GitHub Copilot in VS Code ----------------------------------------------------------


def vscode_user(home: Path, product: str = "Code") -> Path:
    """The user folder of VS Code (`Code`, `Code - Insiders`) or Cursor on this OS, where
    a scan run here reads it."""
    return user_dir(ScanContext(home, os.environ, sys.platform, [], say=lambda _t: None), product)


def vscode_requests(turns: Turns, start: datetime | None = None) -> list[dict[str, Any]]:
    """One chat request per user turn, answered by the assistant turn after it: the user
    text at `timestamp`, the answer as a markdown part at `responseTimestamp`."""
    requests: list[dict[str, Any]] = []
    for i, ((role, text), at) in enumerate(zip(turns, times(len(turns), start), strict=True)):
        if role == "user":
            requests.append(
                {"requestId": f"request_{i}", "timestamp": ms(at), "message": {"text": text}}
            )
        else:
            requests[-1].update(
                response=[{"value": text, "isTrusted": False}],
                responseTimestamp=ms(at),
                modelState={"value": 1, "completedAt": ms(at)},
            )
    return requests


def _vscode_session_path(user: Path, ws: str | None, session_id: str, suffix: str) -> Path:
    folder = (
        user / "workspaceStorage" / ws / "chatSessions"
        if ws
        else user / "globalStorage" / "emptyWindowChatSessions"
    )
    folder.mkdir(parents=True, exist_ok=True)
    return folder / f"{session_id}{suffix}"


def vscode_state(session_id: str, requests: list[dict[str, Any]], **state: Any) -> dict[str, Any]:
    first = requests[0]["timestamp"] if requests else ms(datetime.now(UTC))
    return {
        "version": 3,
        "sessionId": session_id,
        "creationDate": first,
        "initialLocation": "panel",
        "responderUsername": "GitHub Copilot",
        "requests": requests,
        **state,
    }


def write_vscode_json(
    user: Path, ws: str | None, session_id: str, requests: list[dict[str, Any]], **state: Any
) -> Path:
    """A session record (`.json`, versions 1 to 3) in workspace `ws`, or in the empty
    window's folder when `ws` is None."""
    path = _vscode_session_path(user, ws, session_id, ".json")
    path.write_text(json.dumps(vscode_state(session_id, requests, **state)), encoding="utf-8")
    return path


def write_vscode_jsonl(
    user: Path, ws: str | None, session_id: str, lines: Sequence[dict[str, Any]]
) -> Path:
    """A session mutation log: `lines` as written, the first `{"kind": 0, "v": state}`."""
    return _write_jsonl(_vscode_session_path(user, ws, session_id, ".jsonl"), lines)


def write_vscode_workspace(user: Path, ws: str, **workspace: str) -> None:
    """`workspaceStorage/<ws>/workspace.json`: `folder=` or `workspace=` a file URI."""
    _write_json(user / "workspaceStorage" / ws / "workspace.json", workspace)


# ---- GitHub Copilot CLI -----------------------------------------------------------------


def copilot_events(
    session_id: str, turns: Turns, *, cwd: str = "/work/app", start: datetime | None = None
) -> list[dict[str, Any]]:
    """A session's events: `session.start`, then one message event per turn."""
    at = times(len(turns) + 1, start)
    events: list[dict[str, Any]] = [
        {
            "type": "session.start",
            "id": f"{session_id}-e0",
            "timestamp": iso(at[0]),
            "parentId": None,
            "data": {
                "sessionId": session_id,
                "startTime": iso(at[0]),
                "version": 1,
                "producer": "copilot-agent",
                "context": {"cwd": cwd, "gitRoot": cwd},
            },
        }
    ]
    for i, ((role, text), t) in enumerate(zip(turns, at[1:], strict=True), start=1):
        kind = "user.message" if role == "user" else "assistant.message"
        events.append(
            {
                "type": kind,
                "id": f"{session_id}-e{i}",
                "timestamp": iso(t),
                "parentId": events[-1]["id"],
                "data": {"messageId": f"{session_id}-m{i}", "content": text},
            }
        )
    return events


def write_copilot_cli_events(
    home: Path,
    session_id: str,
    events: Sequence[dict[str, Any]],
    *,
    copilot_home: Path | None = None,
    flat: bool = False,
) -> Path:
    """`session-state/<id>/events.jsonl`, or the older flat `session-state/<id>.jsonl`."""
    state = (copilot_home or home / ".copilot") / "session-state"
    path = state / f"{session_id}.jsonl" if flat else state / session_id / "events.jsonl"
    return _write_jsonl(path, events)


# ---- Cursor -----------------------------------------------------------------------------


@dataclass
class CursorComposer:
    id: str
    bubbles: list[dict[str, Any]]  # in conversation order
    created: int
    folder: str = ""  # where its composer header places it; "" no header
    inline: bool = False  # an older composer: its bubbles inside composerData
    uri: dict[str, Any] = field(default_factory=dict)  # its header's URI, else `fsPath` folder


def cursor_composer(
    cid: str,
    turns: Turns,
    *,
    start: datetime | None = None,
    folder: str = "/work/app",
    inline: bool = False,
) -> CursorComposer:
    """A composer whose bubble ids do not sort in conversation order (as UUIDs do not)."""
    at = times(len(turns), start)
    bubbles = [
        {
            "_v": 3,
            "bubbleId": f"{cid}-b{len(turns) - i}",
            "type": 1 if role == "user" else 2,
            "text": text,
            "createdAt": iso(t),
        }
        for i, ((role, text), t) in enumerate(zip(turns, at, strict=True))
    ]
    return CursorComposer(cid, bubbles, ms(at[0]) if at else 0, folder, inline)


def _kv_tables(conn: sqlite3.Connection) -> None:
    conn.execute("CREATE TABLE ItemTable (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")
    conn.execute("CREATE TABLE cursorDiskKV (key TEXT UNIQUE ON CONFLICT REPLACE, value BLOB)")


def write_cursor_state_db(
    user: Path,
    composers: Sequence[CursorComposer],
    *,
    rows: Sequence[tuple[str, Any]] = (),
) -> Path:
    """`globalStorage/state.vscdb`: the composer headers, a `composerData:` row per
    composer and a `bubbleId:` row per bubble of a modern one, plus `rows` as given."""
    path = user / "globalStorage" / "state.vscdb"
    path.parent.mkdir(parents=True, exist_ok=True)
    headers = {
        "allComposers": [
            {"composerId": c.id, "workspaceIdentifier": {"uri": c.uri or {"fsPath": c.folder}}}
            for c in composers
            if c.folder or c.uri
        ]
    }
    with closing(sqlite3.connect(path)) as conn:
        _kv_tables(conn)
        conn.execute(
            "INSERT INTO ItemTable VALUES ('composer.composerHeaders', ?)", (json.dumps(headers),)
        )
        for c in composers:
            data: dict[str, Any] = {
                "_v": 13,
                "composerId": c.id,
                "createdAt": c.created,
                "lastUpdatedAt": c.created + 1000 * len(c.bubbles),
            }
            if c.inline:
                data["conversation"] = c.bubbles
            else:
                data["fullConversationHeadersOnly"] = [
                    {"bubbleId": b["bubbleId"], "type": b["type"]} for b in c.bubbles
                ]
                for b in c.bubbles:
                    conn.execute(
                        "INSERT INTO cursorDiskKV VALUES (?, ?)",
                        (f"bubbleId:{c.id}:{b['bubbleId']}", json.dumps(b).encode()),
                    )
            conn.execute(
                "INSERT INTO cursorDiskKV VALUES (?, ?)",
                (f"composerData:{c.id}", json.dumps(data).encode()),
            )
        conn.executemany("INSERT INTO cursorDiskKV VALUES (?, ?)", rows)
        conn.commit()
    return path


def write_cursor_workspace_db(
    user: Path, ws: str, folder: str, composer_ids: Sequence[str]
) -> Path:
    """An older Cursor's workspace store, listing its composers, and its `workspace.json`."""
    write_vscode_workspace(user, ws, folder=Path(folder).as_uri())
    path = user / "workspaceStorage" / ws / "state.vscdb"
    listed = {"allComposers": [{"composerId": cid} for cid in composer_ids]}
    with closing(sqlite3.connect(path)) as conn:
        _kv_tables(conn)
        conn.execute(
            "INSERT INTO ItemTable VALUES ('composer.composerData', ?)", (json.dumps(listed),)
        )
        conn.commit()
    return path


def protobuf_children(ids: Sequence[str], *, extra: bytes = b"") -> bytes:
    """A cursor-agent root blob: field 1 (length-delimited, 32 bytes) per message id."""
    return extra + b"".join(b"\x0a\x20" + bytes.fromhex(i) for i in ids)


def cursor_agent_messages(turns: Turns) -> list[dict[str, Any]]:
    """The messages cursor-agent stores for `turns`: a system prompt first, each user turn
    wrapped with its `<user_info>` preamble, each answer after a reasoning block."""
    out: list[dict[str, Any]] = [{"role": "system", "content": "You are a coding agent."}]
    for role, text in turns:
        if role == "user":
            wrapped = f"<user_info>OS: linux</user_info>\n<user_query>\n{text}\n</user_query>"
            out.append({"role": "user", "content": [{"type": "text", "text": wrapped}]})
        else:
            blocks = [{"type": "reasoning", "text": "thinking"}, {"type": "text", "text": text}]
            out.append({"role": "assistant", "content": blocks})
    return out


def write_cursor_agent_store(
    home: Path,
    agent_id: str,
    messages: Sequence[dict[str, Any]],
    *,
    cwd: str = "/work/app",
    created_ms: int | None = None,
    config_dir: Path | None = None,
    root: bytes | None = None,
) -> Path:
    """`chats/<md5(cwd)>/<agent id>/store.db` and its `meta.json`: one content-addressed
    blob per message, a root blob listing them (or `root` as given), and the metadata row
    as hex-encoded JSON."""
    folder = (
        (config_dir or home / ".cursor")
        / "chats"
        / hashlib.md5(cwd.encode(), usedforsecurity=False).hexdigest()
    )
    path = folder / agent_id / "store.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    created = created_ms if created_ms is not None else ms(times(1)[0])
    datas = [json.dumps(m).encode() for m in messages]
    ids = [hashlib.sha256(d).hexdigest() for d in datas]
    blobs = dict(zip(ids, datas, strict=True))
    root_blob = root if root is not None else protobuf_children(ids)
    root_id = hashlib.sha256(root_blob).hexdigest()
    meta = {"agentId": agent_id, "latestRootBlobId": root_id, "name": "chat", "createdAt": created}
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT)")
        conn.execute("CREATE TABLE blobs (id TEXT PRIMARY KEY, data BLOB)")
        conn.execute("INSERT INTO meta VALUES ('0', ?)", (json.dumps(meta).encode().hex(),))
        conn.executemany("INSERT INTO blobs VALUES (?, ?)", [*blobs.items(), (root_id, root_blob)])
        conn.commit()
    _write_json(
        path.parent / "meta.json",
        {
            "createdAtMs": created,
            "updatedAtMs": created + 60_000,
            "cwd": cwd,
            "hasConversation": True,
            "schemaVersion": 1,
            "title": "chat",
        },
    )
    return path
