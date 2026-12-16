"""The shapes every transcript client shares, and the helpers their parsers use."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from server.cli._transcripts.sqlite_read import StoreCopies, StoreTooLarge
from server.cli.client_state import switch_word

# Injected client wrapper blocks that may precede or wrap user prompts.
_INJECTED_TAG_NAMES = (
    "system-reminder|environment_context|command-name|command-message|"
    "command-args|local-command-stdout|local-command-caveat|user_instructions|"
    "turn_aborted|ide_opened_file|ide_selection|ide_context|task-notification|"
    "user_shell_command|subagent_notification|bash-input|bash-stdout|bash-stderr"
)
_INJECTED_TAG_RE = re.compile(
    rf"<({_INJECTED_TAG_NAMES})\b[^>]*>[\s\S]*?</\1>",
    re.IGNORECASE,
)
# The blocks the plugin strips before it reads a switch: all of them but the skill's command
# echo (`command-*`), which the plugin's `isSwitchRow` reads.
_PROMPT_BLOCK_NAMES = "|".join(
    name for name in _INJECTED_TAG_NAMES.split("|") if not name.startswith("command-")
)
# One such block at the start of a text, and the space after it. A block ends at the first
# closing tag of its name, even one inside its own content.
_PROMPT_BLOCK_LEAD_RE = re.compile(
    rf"<({_PROMPT_BLOCK_NAMES})\b[^>]*>[\s\S]*?</\1>\s*", re.IGNORECASE
)
_PROMPT_BLOCK_CLOSE_RE = re.compile(rf"</(?:{_PROMPT_BLOCK_NAMES})\s*>", re.IGNORECASE)


def _strip_injected_tags(text: str) -> str:
    return _INJECTED_TAG_RE.sub("", text).strip()


def _typed_text(block: str) -> str:
    """A text block as typed, without the client blocks that open it (the plugin's
    `typedText`). Where one of them held a closing tag of such a block in its own content,
    the strip ended there and what is left may be that block's text, such as a file a shell
    command printed: text that still holds such a closing tag reads as nothing unless it is
    an `off-record` line, which only keeps more out."""
    text = block.strip()
    stripped = False
    while m := _PROMPT_BLOCK_LEAD_RE.match(text):
        text = text[m.end() :]
        stripped = True
    if stripped and _PROMPT_BLOCK_CLOSE_RE.search(text):
        sw = switch_word(text)
        if sw is None or sw[0] != "off-record":
            return ""
    return text


def switch_text(blocks: Iterable[str]) -> str:
    """The text a prompt's `loom:` switch is read from (the plugin's `promptText`): its text
    blocks, each without the client blocks that open it, joined by newlines. The text after
    them stays as typed, so the rest of a switch matches the key its prompt hook stored."""
    return "\n".join(t for t in map(_typed_text, blocks) if t)


@dataclass(frozen=True)
class SessionTurn:
    role: str  # "user" | "assistant" | "tool" (images a Claude Code tool returned)
    content: str
    timestamp: str = ""  # ISO-8601; "" unknown
    native_id: str = ""  # the source's message id; "" none
    # The text a `loom:` switch is read from when it is not `content`: a prompt's text
    # blocks without the lines for its images, each as typed after the client blocks that
    # open it (`switch_text`). None: `content`.
    switch_text: str | None = None


@dataclass(frozen=True)
class SessionInfo:
    client: str  # a `--client` id
    session_id: str
    project: str  # absolute path; "" unknown
    path: Path  # the file or database it came from
    size_bytes: int  # file size, or stored row bytes for a database; 0 unknown
    first_ts: str
    last_ts: str
    project_hash: str = ""  # Gemini CLI: sha256 of the project root
    # `path` is a store of many sessions (Cursor's state.vscdb, an opencode database),
    # whose change time is not this session's
    shared_store: bool = False


@dataclass(frozen=True)
class Skipped:
    path: Path
    reason: str  # printed as "skipped <path>: <reason>"


def _quiet(_text: str) -> None:
    return None


@dataclass(frozen=True)
class ScanContext:
    home: Path
    env: Mapping[str, str]
    platform: str  # sys.platform
    skipped: list[Skipped]
    say: Callable[[str], None]  # a stderr line ("copying …")
    show: Callable[[str], None] = _quiet  # the status line
    copies: StoreCopies = field(default_factory=StoreCopies)  # the run closes them


@dataclass(frozen=True)
class TranscriptClient:
    id: str
    label: str  # "Gemini CLI"
    plugin: bool  # a Loom coding-agent plugin records it: its off-the-record state applies
    scan: Callable[[ScanContext], Iterator[SessionInfo]]
    turns: Callable[[SessionInfo, ScanContext], list[SessionTurn]]


def close_line(label: str, path: Path, size: int) -> str:
    """Why a store the app holds is skipped: copying it would fill the temp disk, or it
    changed under every copy."""
    return f"{label} holds {path} and it is {format_bytes(size)}; close {label} and run again"


def read_or_reason[T](path: Path, label: str, read: Callable[[], T]) -> tuple[T | None, str]:
    """`(read(), "")`, or `(None, why)` when the file or store cannot be read."""
    try:
        return read(), ""
    except StoreTooLarge as e:
        return None, close_line(label, path, e.size)
    except (OSError, sqlite3.Error, ValueError) as e:
        return None, f"cannot read: {type(e).__name__}"


def guarded[T](ctx: ScanContext, path: Path, label: str, read: Callable[[], T]) -> T | None:
    """`read()`, or None with the file named in `ctx.skipped` when it cannot be read: one
    unreadable file or store never ends a scan."""
    value, reason = read_or_reason(path, label, read)
    if reason:
        ctx.skipped.append(Skipped(path, reason))
    return value


def turn_msg_ids(turns: Sequence[tuple[str, str]]) -> list[str]:
    """One msg_id per `(role, content)` turn, plus how many identical turns came before
    it. The server skips a (thread, msg_id) that already landed, so a re-import writes
    only the turns that are new, and a turn inserted mid-file does not shift the ids of
    the turns after it."""
    seen: dict[tuple[str, str], int] = {}
    out: list[str] = []
    for pair in turns:
        n = seen.get(pair, 0)
        seen[pair] = n + 1
        out.append(hashlib.sha256(f"{pair[0]}\n{n}\n{pair[1]}".encode()).hexdigest()[:32])
    return out


def iso_from_ms(ms: object) -> str:
    """Epoch milliseconds as ISO-8601 UTC; "" for a missing or impossible value."""
    if not isinstance(ms, (int, float)) or isinstance(ms, bool) or ms <= 0:
        return ""
    try:
        dt = datetime.fromtimestamp(ms / 1000, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return ""
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _try_parse_iso_ts(raw: str) -> datetime | None:
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        dt = dt if dt.tzinfo else dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _ts_cmp(candidate: str, current: str, *, pick_later: bool) -> bool:
    cand_dt = _try_parse_iso_ts(candidate)
    curr_dt = _try_parse_iso_ts(current)
    if cand_dt is not None and curr_dt is not None:
        return cand_dt > curr_dt if pick_later else cand_dt < curr_dt
    if cand_dt is not None:
        return True
    if curr_dt is not None:
        return False
    return candidate > current if pick_later else candidate < current


def _update_ts_bounds(first_ts: str, last_ts: str, ts: str) -> tuple[str, str]:
    if not ts:
        return first_ts, last_ts
    if not first_ts or _ts_cmp(ts, first_ts, pick_later=False):
        first_ts = ts
    if not last_ts or _ts_cmp(ts, last_ts, pick_later=True):
        last_ts = ts
    return first_ts, last_ts


def ts_bounds(turns: Sequence[SessionTurn], *extra: str) -> tuple[str, str]:
    """The earliest and latest of the turns' times and `extra`."""
    first, last = "", ""
    for ts in (*extra, *(t.timestamp for t in turns)):
        first, last = _update_ts_bounds(first, last, ts)
    return first, last


def _read_jsonl_records(path: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8", errors="replace") as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if isinstance(obj, dict):
                records.append(obj)
    return records


def format_bytes(num_bytes: int) -> str:
    """Format a byte count concisely for CLI output."""
    if num_bytes < 1024:
        return f"{num_bytes} B"
    if num_bytes < 1024 * 1024:
        return f"{num_bytes / 1024:.1f} KiB"
    if num_bytes < 1024**3:
        return f"{num_bytes / (1024 * 1024):.1f} MiB"
    return f"{num_bytes / 1024**3:.1f} GiB"


def _parse_ts(raw: str, fallback_path: Path) -> datetime:
    dt = _try_parse_iso_ts(raw)
    if dt is not None:
        return dt
    try:
        return datetime.fromtimestamp(fallback_path.stat().st_mtime, tz=UTC)
    except OSError:
        return datetime.now(UTC)


def session_sort_key(sess: SessionInfo) -> datetime:
    """When a session was last active: its last turn, else its first, else the mtime
    of its file."""
    return _parse_ts(sess.last_ts or sess.first_ts, sess.path)


def filter_by_retention(
    sessions: Sequence[SessionInfo],
    retention_days: int,
    *,
    now: datetime | None = None,
) -> tuple[list[SessionInfo], int]:
    """Drop sessions whose last timestamp is older than ``retention_days``."""
    if retention_days <= 0:
        return list(sessions), 0
    cutoff = (now or datetime.now(UTC)) - timedelta(days=retention_days)
    kept = [s for s in sessions if session_sort_key(s) >= cutoff]
    return kept, len(sessions) - len(kept)
