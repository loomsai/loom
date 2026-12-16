"""opencode sessions: its SQLite store (2.x `session_v2`, 1.x `session`) and the older
JSON tree under `storage/`, read only. A session id found in a newer generation is read
from that generation alone."""

from __future__ import annotations

import json
import sqlite3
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
    guarded,
    iso_from_ms,
)
from server.cli._transcripts.sqlite_read import has_columns, read_store, tables

UNKNOWN = "unknown opencode database format"
UNKNOWN_V1 = "opencode 1.x tables in an unknown format"
_SESSION_COLS = ("id", "directory", "title", "parent_id", "time_created", "time_updated")
_V2_MESSAGE_COLS = ("id", "session_id", "type", "time_created", "data", "seq")
_V2_PART_COLS = ("message_id", "session_id", "type", "ordinal", "data")  # session_part: optional
_V1_MESSAGE_COLS = ("id", "session_id", "time_created", "data")
_V1_PART_COLS = ("id", "message_id", "session_id", "data")
_GENERATIONS = ("v2", "v1", "tree")


def _generations(conn: sqlite3.Connection) -> tuple[list[str], bool]:
    """The generations of the store this reader knows, newest first, and whether the store
    also holds a table set with columns it does not know. An unknown 2.x set leaves out
    the 1.x one too, whose copy of a session could stand in for the newer one."""
    have = tables(conn)
    gens: list[str] = []
    if {"session_v2", "session_message"} & have:
        if not (
            {"session_v2", "session_message"} <= have
            and has_columns(conn, "session_v2", _SESSION_COLS)
            and has_columns(conn, "session_message", _V2_MESSAGE_COLS)
            and ("session_part" not in have or has_columns(conn, "session_part", _V2_PART_COLS))
        ):
            return [], True
        gens.append("v2")
    if {"session", "message", "part"} <= have:
        if not (
            has_columns(conn, "session", _SESSION_COLS)
            and has_columns(conn, "message", _V1_MESSAGE_COLS)
            and has_columns(conn, "part", _V1_PART_COLS)
        ):
            return gens, True
        gens.append("v1")
    return gens, False


_SESSIONS_SQL = {
    "v2": (
        "SELECT session_id, sum(length(data)) FROM session_message GROUP BY session_id",
        "SELECT id, directory, title, parent_id, time_created, time_updated FROM session_v2",
    ),
    "v1": (
        "SELECT session_id, sum(length(data)) FROM part GROUP BY session_id",
        "SELECT id, directory, title, parent_id, time_created, time_updated FROM session",
    ),
}


def _read_sessions(
    conn: sqlite3.Connection,
) -> tuple[list[tuple[str, list[tuple[Any, ...]]]], bool]:
    """Per generation of the store this reader knows, its top-level sessions with their
    stored bytes, and whether the store holds a table set in an unknown format too."""
    gens, unknown = _generations(conn)
    out = []
    for gen in gens:
        sizes_sql, sessions_sql = _SESSIONS_SQL[gen]
        sizes = dict(conn.execute(sizes_sql).fetchall())
        rows = [
            (*row, sizes[row[0]])
            for row in conn.execute(sessions_sql).fetchall()
            if row[0] in sizes and not row[3]  # a child session is a subagent's
        ]
        out.append((gen, rows))
    return out, unknown


def _read_turn_rows(
    conn: sqlite3.Connection, session_id: str
) -> tuple[str, list[tuple[Any, ...]], list[tuple[Any, ...]]]:
    gens, _ = _generations(conn)
    in_v2 = (
        "v2" in gens
        and conn.execute("SELECT 1 FROM session_v2 WHERE id=? LIMIT 1", (session_id,)).fetchone()
    )
    if in_v2:
        msgs = conn.execute(
            "SELECT id, type, time_created, data FROM session_message"
            " WHERE session_id=? AND type IN ('user','assistant') ORDER BY seq",
            (session_id,),
        ).fetchall()
        parts = (
            conn.execute(
                "SELECT message_id, data FROM session_part"
                " WHERE session_id=? AND type='text' ORDER BY message_id, ordinal",
                (session_id,),
            ).fetchall()
            if "session_part" in tables(conn)
            else []
        )
        return "v2", msgs, parts
    if "v1" in gens:
        msgs = conn.execute(
            "SELECT id, NULL, time_created, data FROM message"
            " WHERE session_id=? ORDER BY time_created, id",
            (session_id,),
        ).fetchall()
        parts = conn.execute(
            "SELECT message_id, data FROM part WHERE session_id=? ORDER BY message_id, id",
            (session_id,),
        ).fetchall()
        return "v1", msgs, parts
    return "", [], []


def _json(raw: object) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        value = json.loads(raw) if isinstance(raw, (str, bytes)) else None
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def _part_text(part: dict[str, Any]) -> str:
    """A text part's text; "" for another kind, or one opencode added or hides."""
    if part.get("type", "text") != "text" or part.get("synthetic") or part.get("ignored"):
        return ""
    text = part.get("text")
    return text.strip() if isinstance(text, str) else ""


def _joined(texts: list[str]) -> str:
    return "\n\n".join(t for t in texts if t)


def _ms(value: object) -> float:
    return float(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0.0


def _time(data: dict[str, Any], name: str) -> object:
    """`data.time.<name>` (epoch ms), or None."""
    times = data.get("time")
    return times.get(name) if isinstance(times, dict) else None


def _turn(mid: str, role: str, data: dict[str, Any], text: str, row_ms: object) -> SessionTurn:
    created = _time(data, "created")
    return SessionTurn(role, text, iso_from_ms(created) or iso_from_ms(row_ms), mid)


def _v2_turns(msgs: list[tuple[Any, ...]], parts: list[tuple[Any, ...]]) -> list[SessionTurn]:
    by_message: dict[str, list[str]] = {}
    for message_id, raw in parts:
        by_message.setdefault(str(message_id), []).append(_part_text(_json(raw)))
    out = []
    for mid, kind, row_ms, raw in msgs:
        data = _json(raw)
        if kind == "user":
            typed = data.get("text")
            text = typed if isinstance(typed, str) else ""
        elif not _time(data, "completed"):
            continue  # an assistant reply still being written
        elif str(mid) in by_message:
            text = _joined(by_message[str(mid)])
        else:
            content = data.get("content")
            listed = content if isinstance(content, list) else []
            text = _joined([_part_text(_json(c)) for c in listed])
        if text.strip():
            out.append(_turn(str(mid), str(kind), data, text.strip(), row_ms))
    return out


def _v1_turns(
    msgs: list[tuple[str, dict[str, Any], object]], parts: dict[str, list[dict[str, Any]]]
) -> list[SessionTurn]:
    """Messages `(id, data, row ms)` with their parts: user and assistant text parts,
    a summary assistant message left out."""
    out = []
    for mid, data, row_ms in msgs:
        role = data.get("role")
        if role not in ("user", "assistant") or (role == "assistant" and data.get("summary")):
            continue
        text = _joined([_part_text(p) for p in parts.get(mid, [])])
        if text:
            out.append(_turn(mid, str(role), data, text, row_ms))
    return out


def _db_turns(rows: tuple[str, list[tuple[Any, ...]], list[tuple[Any, ...]]]) -> list[SessionTurn]:
    gen, msgs, parts = rows
    if gen == "v2":
        return _v2_turns(msgs, parts)
    by_message: dict[str, list[dict[str, Any]]] = {}
    for message_id, raw in parts:
        by_message.setdefault(str(message_id), []).append(_json(raw))
    return _v1_turns([(str(m), _json(raw), ms) for m, _, ms, raw in msgs], by_message)


# ---- the JSON tree: storage/session/<project>/<id>.json, message/<id>/, part/<message>/


def _read_json(path: Path) -> dict[str, Any]:
    return _json(path.read_text(encoding="utf-8"))


def _tree_turns(session_file: Path) -> list[SessionTurn]:
    storage = session_file.parent.parent.parent
    sid = session_file.stem
    msgs = [_read_json(p) for p in sorted((storage / "message" / sid).glob("*.json"))]
    msgs.sort(key=lambda m: (_ms(_time(m, "created")), str(m.get("id") or "")))
    parts = {
        str(m.get("id") or ""): [
            _read_json(p) for p in sorted((storage / "part" / str(m.get("id"))).glob("*.json"))
        ]
        for m in msgs
    }
    return _v1_turns([(str(m.get("id") or ""), m, None) for m in msgs], parts)


def _tree_size(storage: Path, sid: str) -> int:
    msgs = list((storage / "message" / sid).glob("*.json"))
    parts = [p for m in msgs for p in (storage / "part" / m.stem).glob("*.json")]
    return sum(p.stat().st_size for p in (*msgs, *parts))


def _data_dir(ctx: ScanContext) -> Path:
    base = ctx.env.get("XDG_DATA_HOME", "").strip()
    return (Path(base).expanduser() if base else ctx.home / ".local" / "share") / "opencode"


def _databases(ctx: ScanContext, data: Path) -> list[Path]:
    named = ctx.env.get("OPENCODE_DB", "").strip()
    if named:
        db = Path(named).expanduser()
        db = db if db.is_absolute() else data / db
        return [db] if db.is_file() else []
    return sorted(p for p in data.glob("opencode*.db") if p.is_file())


def _db_sessions(ctx: ScanContext, db: Path) -> list[tuple[str, list[SessionInfo]]]:
    def read() -> tuple[list[tuple[str, list[tuple[Any, ...]]]], bool]:
        return read_store(db, _read_sessions, label=LABEL, say=ctx.say, copies=ctx.copies)

    got = guarded(ctx, db, LABEL, read)
    if got is None:
        return []
    known, unknown = got
    if not known:
        ctx.skipped.append(Skipped(db, UNKNOWN))
    elif unknown:
        ctx.skipped.append(Skipped(db, UNKNOWN_V1))
    return [
        (
            gen,
            [
                SessionInfo(
                    client=CLIENT_ID,
                    session_id=str(sid),
                    project=str(directory or ""),
                    path=db,
                    size_bytes=int(size or 0),
                    first_ts=iso_from_ms(created),
                    last_ts=iso_from_ms(updated) or iso_from_ms(created),
                    shared_store=True,
                )
                for sid, directory, _title, _parent, created, updated, size in rows
            ],
        )
        for gen, rows in known
    ]


def _tree_info(storage: Path, path: Path) -> SessionInfo | None:
    data = _read_json(path)
    if data.get("parentID") or not data.get("id"):
        return None
    sid = str(data["id"])
    size = _tree_size(storage, sid)
    if not size:
        return None
    created, updated = _time(data, "created"), _time(data, "updated")
    return SessionInfo(
        client=CLIENT_ID,
        session_id=sid,
        project=str(data.get("directory") or ""),
        path=path,
        size_bytes=size,
        first_ts=iso_from_ms(created),
        last_ts=iso_from_ms(updated) or iso_from_ms(created),
    )


def scan(ctx: ScanContext) -> Iterator[SessionInfo]:
    data = _data_dir(ctx)
    found: dict[str, list[SessionInfo]] = {gen: [] for gen in _GENERATIONS}
    for db in _databases(ctx, data):
        for gen, infos in _db_sessions(ctx, db):
            found[gen].extend(infos)
    storage = data / "storage"
    if storage.is_dir():
        for path in sorted(storage.glob("session/*/*.json")):
            info = guarded(ctx, path, LABEL, partial(_tree_info, storage, path))
            if info is not None:
                found["tree"].append(info)
    seen: set[str] = set()
    for gen in _GENERATIONS:
        newer = set(seen)
        for info in found[gen]:
            if info.session_id not in newer:
                seen.add(info.session_id)
                yield info


def turns(info: SessionInfo, ctx: ScanContext) -> list[SessionTurn]:
    if info.path.suffix == ".json":
        return _tree_turns(info.path)

    def read(conn: sqlite3.Connection) -> tuple[str, list[Any], list[Any]]:
        return _read_turn_rows(conn, info.session_id)

    return _db_turns(read_store(info.path, read, label=LABEL, say=ctx.say, copies=ctx.copies))


CLIENT_ID = "opencode"
LABEL = "opencode"
CLIENT = TranscriptClient(id=CLIENT_ID, label=LABEL, plugin=False, scan=scan, turns=turns)
