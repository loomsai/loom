"""Cursor conversations, read only: the IDE's composers in `User/globalStorage/state.vscdb`
and the cursor-agent CLI's chats in `$CURSOR_CONFIG_DIR/chats/*/<agent id>/store.db`
(default `~/.cursor`).

The IDE store can be tens of gigabytes. A scan reads the composer headers, one `ItemTable`
row, and the `composerData:` rows by a range of the unique key, never a `LIKE`. It reads no
message except, by its key, the first one of a conversation the headers place in no folder,
to find its project. A conversation's `bubbleId:<composer id>:` rows are read by a range
of the key when it is listed or imported. A modern composer lists its bubbles in
`fullConversationHeadersOnly`; an older one holds them inline in `conversation`.

A cursor-agent store holds content-addressed blobs: the root blob is a protobuf message
whose field 1 lists the 32-byte ids of the message blobs in order, and each message blob
is JSON `{role, content}`. It keeps no time per message.
"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from typing import Any

from server.cli._transcripts.model import (
    ScanContext,
    SessionInfo,
    SessionTurn,
    Skipped,
    TranscriptClient,
    _try_parse_iso_ts,
    guarded,
    iso_from_ms,
    read_or_reason,
)
from server.cli._transcripts.sqlite_read import read_store, tables
from server.cli._transcripts.vscode_layout import path_of, user_dir, workspace_folder

UNKNOWN_STORE = "unknown Cursor store format"
UNKNOWN_AGENT = "unknown cursor-agent store format"
# The size is the row's bytes: `length` of a TEXT value counts characters.
_COMPOSERS_SQL = (
    "SELECT key, value, length(CAST(value AS BLOB)) FROM cursorDiskKV"
    " WHERE key >= 'composerData:' AND key < 'composerData;'"
)
# not a setting: SQLite builds before 3.32 bind at most 999 parameters per statement
_IDS_PER_SELECT = 500
_USER_QUERY = re.compile(r"<user_query>([\s\S]*?)</user_query>")
_USER_INFO = re.compile(r"<user_info>[\s\S]*?</user_info>")


def _json(raw: object) -> Any:
    """A stored value parsed; None for a null or malformed one."""
    if isinstance(raw, bytes):
        raw = raw.decode("utf-8", errors="replace")
    if not isinstance(raw, str):
        return None
    try:
        return json.loads(raw)
    except ValueError:
        return None


def _read[T](ctx: ScanContext, db: Path, read: Callable[[sqlite3.Connection], T]) -> T:
    return read_store(db, read, label=LABEL, say=ctx.say, copies=ctx.copies)


def _when(value: object) -> str:
    """A Cursor time, ISO-8601 or epoch milliseconds, as ISO-8601; "" unknown."""
    if isinstance(value, str) and _try_parse_iso_ts(value):
        return value
    return iso_from_ms(value)


# ---- the IDE ------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Composer:
    id: str
    created: object
    updated: object
    size: int  # bytes of its composerData row
    bubble_folder: str  # the folder its first bubble names; "" unknown


@dataclass(frozen=True)
class _IdeStore:
    header_folders: dict[str, str]  # composer id -> folder, from the composer headers
    composers: list[_Composer]
    unknown: int  # composers in a format this reader does not know


def _header_folders(headers: object) -> dict[str, str]:
    listed = headers.get("allComposers") if isinstance(headers, dict) else None
    out = {}
    for h in listed if isinstance(listed, list) else []:
        if not isinstance(h, dict) or not isinstance(h.get("composerId"), str):
            continue
        ident = h.get("workspaceIdentifier")
        folder = path_of(ident.get("uri")) if isinstance(ident, dict) else ""
        if folder:
            out[h["composerId"]] = folder
    return out


def _bubble_folder(bubble: object) -> str:
    if not isinstance(bubble, dict):
        return ""
    uris = bubble.get("workspaceUris")
    first = uris[0] if isinstance(uris, list) and uris else None
    return path_of(bubble.get("workspaceProjectDir")) or path_of(first)


def _first_bubble(
    conn: sqlite3.Connection, cid: str, heads: list[Any], inline: list[Any]
) -> object:
    if not heads:
        return inline[0] if inline else None
    bid = heads[0].get("bubbleId") if isinstance(heads[0], dict) else None
    row = conn.execute(
        "SELECT value FROM cursorDiskKV WHERE key = ?", (f"bubbleId:{cid}:{bid}",)
    ).fetchone()
    return _json(row[0]) if row else None


def _read_composers(conn: sqlite3.Connection) -> _IdeStore | None:
    """Every composer that holds a conversation; None for a store without Cursor's
    tables. The first bubble is read only for a composer its header places nowhere."""
    if not {"ItemTable", "cursorDiskKV"} <= tables(conn):
        return None
    row = conn.execute(
        "SELECT value FROM ItemTable WHERE key = 'composer.composerHeaders'"
    ).fetchone()
    folders = _header_folders(_json(row[0]) if row else None)
    composers, unknown = [], 0
    for key, raw, size in conn.execute(_COMPOSERS_SQL):
        data = _json(raw)
        if not isinstance(data, dict):
            continue  # a null or malformed value: that row only
        listed, held = data.get("fullConversationHeadersOnly"), data.get("conversation")
        if not isinstance(listed, list) and not isinstance(held, list):
            # A versioned composer with neither list is in a format this reader does not
            # know; a row without `_v` holds no conversation.
            if "_v" in data:
                unknown += 1
            continue
        heads = listed if isinstance(listed, list) else []
        inline = held if isinstance(held, list) else []
        if not heads and not inline:
            continue  # a draft
        cid = str(key).removeprefix("composerData:")
        bubble = "" if cid in folders else _bubble_folder(_first_bubble(conn, cid, heads, inline))
        composers.append(
            _Composer(cid, data.get("createdAt"), data.get("lastUpdatedAt"), size, bubble)
        )
    return _IdeStore(folders, composers, unknown)


def _workspace_composers(conn: sqlite3.Connection) -> list[str]:
    """The composer ids an older Cursor listed in a workspace's own store."""
    if "ItemTable" not in tables(conn):
        return []
    row = conn.execute("SELECT value FROM ItemTable WHERE key = 'composer.composerData'").fetchone()
    data = _json(row[0]) if row else None
    listed = data.get("allComposers") if isinstance(data, dict) else None
    return [
        c["composerId"]
        for c in (listed if isinstance(listed, list) else [])
        if isinstance(c, dict) and isinstance(c.get("composerId"), str)
    ]


def _workspace_folders(ctx: ScanContext, user: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for db in sorted(user.glob("workspaceStorage/*/state.vscdb")):
        folder = workspace_folder(db.parent)
        if not folder:
            continue
        ids = guarded(ctx, db, LABEL, partial(_read, ctx, db, _workspace_composers))
        for cid in ids or []:
            out.setdefault(cid, folder)
    return out


def _ide_sessions(ctx: ScanContext) -> Iterator[SessionInfo]:
    user = user_dir(ctx, "Cursor")
    db = user / "globalStorage" / "state.vscdb"
    if not db.is_file():
        return
    store, reason = read_or_reason(db, LABEL, partial(_read, ctx, db, _read_composers))
    if reason or store is None:
        ctx.skipped.append(Skipped(db, reason or UNKNOWN_STORE))
        return
    if store.unknown:
        ctx.skipped.append(
            Skipped(db, f"{store.unknown} Cursor conversations in an unknown format")
        )
    placed = store.header_folders
    older = (
        _workspace_folders(ctx, user) if any(c.id not in placed for c in store.composers) else {}
    )
    for c in store.composers:
        first = _when(c.created)
        yield SessionInfo(
            client=CLIENT_ID,
            session_id=c.id,
            project=placed.get(c.id) or older.get(c.id) or c.bubble_folder,
            path=db,
            size_bytes=c.size,
            first_ts=first,
            last_ts=_when(c.updated) or first,
            shared_store=True,
        )


def _bubble_turn(bubble: object, bid: str) -> SessionTurn | None:
    if not isinstance(bubble, dict):
        return None
    texts = (bubble.get("text"), bubble.get("rawText"))
    text = next((t.strip() for t in texts if isinstance(t, str) and t.strip()), "")
    if not text:
        return None  # a tool call or thinking only
    role = "user" if bubble.get("type") == 1 else "assistant"
    ts = _when(bubble.get("createdAt")) or iso_from_ms(bubble.get("timestamp"))
    return SessionTurn(role, text, ts, bid or str(bubble.get("bubbleId") or ""))


def _read_bubbles(conn: sqlite3.Connection, cid: str) -> list[SessionTurn]:
    row = conn.execute(
        "SELECT value FROM cursorDiskKV WHERE key = ?", (f"composerData:{cid}",)
    ).fetchone()
    data = _json(row[0]) if row else None
    if not isinstance(data, dict):
        return []
    heads = data.get("fullConversationHeadersOnly")
    if not isinstance(heads, list) or not heads:
        inline = data.get("conversation")
        found = [_bubble_turn(b, "") for b in inline] if isinstance(inline, list) else []
        return [t for t in found if t is not None]
    prefix = f"bubbleId:{cid}:"
    by_id: dict[str, SessionTurn | None] = {}
    # `;` follows `:`, so the range is exactly this composer's keys, on the unique index.
    for key, raw in conn.execute(
        "SELECT key, value FROM cursorDiskKV WHERE key >= ? AND key < ?",
        (prefix, f"bubbleId:{cid};"),
    ):
        bid = str(key).removeprefix(prefix)
        by_id[bid] = _bubble_turn(_json(raw), bid)
    ordered = (by_id.get(str(h.get("bubbleId"))) for h in heads if isinstance(h, dict))
    return [t for t in ordered if t is not None]


# ---- cursor-agent -------------------------------------------------------------------------


def _varint(buf: bytes, i: int) -> tuple[int, int]:
    value = shift = 0
    while True:
        if i >= len(buf) or shift > 63:
            raise ValueError("truncated varint")
        byte = buf[i]
        i += 1
        value |= (byte & 0x7F) << shift
        if byte < 0x80:
            return value, i
        shift += 7


def child_ids(blob: bytes) -> list[str] | None:
    """The message blob ids a root blob lists (field 1, 32 bytes each), in order; None
    when it is not the protobuf this reader knows."""
    out, i = [], 0
    try:
        while i < len(blob):
            key, i = _varint(blob, i)
            field, wire = key >> 3, key & 7
            if wire == 0:
                _, i = _varint(blob, i)
            elif wire in (1, 5):
                i += 8 if wire == 1 else 4
            elif wire == 2:
                size, i = _varint(blob, i)
                if field == 1 and size == 32:
                    out.append(blob[i : i + size].hex())
                i += size
            else:
                return None
    except ValueError:
        return None
    return out if i == len(blob) else None


def _agent_head(conn: sqlite3.Connection) -> tuple[dict[str, Any], list[str]] | None:
    """The store's metadata and its message blob ids in order; None for a store in an
    unknown format. The metadata row holds hex-encoded JSON."""
    if not {"meta", "blobs"} <= tables(conn):
        return None
    row = conn.execute("SELECT value FROM meta WHERE key = '0'").fetchone()
    raw = row[0] if row else None
    try:
        text = raw.decode("ascii") if isinstance(raw, bytes) else raw
        meta = json.loads(bytes.fromhex(text)) if isinstance(text, str) else None
    except ValueError:
        return None
    root_id = meta.get("latestRootBlobId") if isinstance(meta, dict) else None
    if not isinstance(meta, dict) or not isinstance(root_id, str):
        return None
    root = conn.execute("SELECT data FROM blobs WHERE id = ?", (root_id,)).fetchone()
    children = child_ids(root[0]) if root and isinstance(root[0], bytes) else None
    return None if children is None else (meta, children)


def _agent_text(content: object, role: str) -> str:
    blocks = [content] if isinstance(content, str) else content
    parts = [
        b if isinstance(b, str) else b.get("text")
        for b in (blocks if isinstance(blocks, list) else [])
        if isinstance(b, str) or (isinstance(b, dict) and b.get("type") == "text")
    ]
    text = "\n".join(p for p in parts if isinstance(p, str))
    if role == "user":
        asked = _USER_QUERY.search(text)
        text = asked.group(1) if asked else _USER_INFO.sub("", text)
    return text.strip()


def _agent_turn(message: object) -> SessionTurn | None:
    """A user or assistant message blob as a turn; None for another role or no text."""
    if not isinstance(message, dict) or message.get("role") not in ("user", "assistant"):
        return None
    role = str(message["role"])
    text = _agent_text(message.get("content"), role)
    return SessionTurn(role, text) if text else None


def _agent_turns(conn: sqlite3.Connection) -> list[SessionTurn]:
    head = _agent_head(conn)
    if head is None:
        return []
    order = head[1]
    found: dict[str, SessionTurn | None] = {}
    unique = list(dict.fromkeys(order))
    for start in range(0, len(unique), _IDS_PER_SELECT):
        batch = unique[start : start + _IDS_PER_SELECT]
        marks = ",".join("?" * len(batch))  # only placeholders: every id is bound
        for bid, data in conn.execute(f"SELECT id, data FROM blobs WHERE id IN ({marks})", batch):
            found[str(bid)] = _agent_turn(_json(data))
    return [t for t in (found.get(b) for b in order) if t is not None]


def _ms(value: object) -> object:
    """A cursor-agent time in milliseconds; a value under 1e12 is in seconds."""
    if isinstance(value, (int, float)) and not isinstance(value, bool) and 0 < value < 1e12:
        return value * 1000
    return value


def _agent_sessions(ctx: ScanContext) -> Iterator[SessionInfo]:
    base = ctx.env.get("CURSOR_CONFIG_DIR", "").strip()
    chats = (Path(base).expanduser() if base else ctx.home / ".cursor") / "chats"
    for db in sorted(chats.glob("*/*/store.db")):
        st = guarded(ctx, db, LABEL, db.stat)  # a chat deleted since the glob: that one only
        if st is None:
            continue
        head, reason = read_or_reason(db, LABEL, partial(_read, ctx, db, _agent_head))
        if reason or head is None:
            ctx.skipped.append(Skipped(db, reason or UNKNOWN_AGENT))
            continue
        store_meta, children = head
        if not children:
            continue
        try:
            beside = json.loads((db.parent / "meta.json").read_text(encoding="utf-8"))
        except (OSError, ValueError):
            beside = None
        meta = beside if isinstance(beside, dict) else {}
        first = iso_from_ms(meta.get("createdAtMs")) or iso_from_ms(
            _ms(store_meta.get("createdAt"))
        )
        cwd = meta.get("cwd")
        yield SessionInfo(
            client=CLIENT_ID,
            session_id=db.parent.name,
            project=cwd if isinstance(cwd, str) else "",
            path=db,
            size_bytes=st.st_size,
            first_ts=first,
            last_ts=iso_from_ms(meta.get("updatedAtMs")) or first,
        )


def scan(ctx: ScanContext) -> Iterator[SessionInfo]:
    yield from _ide_sessions(ctx)
    yield from _agent_sessions(ctx)


def turns(info: SessionInfo, ctx: ScanContext) -> list[SessionTurn]:
    """A conversation's turns. cursor-agent turns carry no time: the import starts them
    at the session's start, one millisecond apart, in order."""
    if info.path.name == "store.db":
        return _read(ctx, info.path, _agent_turns)
    return _read(ctx, info.path, partial(_read_bubbles, cid=info.session_id))


CLIENT_ID = "cursor"
LABEL = "Cursor"
CLIENT = TranscriptClient(id=CLIENT_ID, label=LABEL, plugin=False, scan=scan, turns=turns)
