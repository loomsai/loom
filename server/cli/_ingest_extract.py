"""The memory extraction a session import queues: the turns of a session its thread does
not hold yet, cut into windows the size the coding-agent plugins send, and the
`memory.set_from_messages` body of each, built as `sessionMemoryBody` in the plugins'
lib/session-memory.mjs builds one, less what only a live session knows (its run, its
branch and lineage), the capture review fields and `session_values`. The plugins read
`session_values` from the transcript rows of the session's own Loom tool calls, and the
server drops a fact that restates one; an import reads turns, not tool calls, so a fact
those calls wrote or were served can be stored again as `imported`. No I/O."""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from server.cli._transcript_exports import ExportTurn
from server.memory.domain.memory_stage import is_coding_capture

# The window the plugins send, so an imported session is extracted as a captured one is.
# not a setting: the plugins' turns per window
MAX_TURNS: Final = 200
# not a setting: the plugins' cut of one message
MAX_MESSAGE_CHARS: Final = 6000
# not a setting: the plugins' characters per window
MAX_TOTAL_CHARS: Final = 120_000
# not a setting: the turns before a window that ride as `last_messages`, as the plugins send
MAX_CONTEXT_TURNS: Final = 20
# not a setting: a window the plugins do not send: fewer turns, or less user and assistant
# text in UTF-8 bytes
MIN_TURNS: Final = 2
MIN_TEXT_BYTES: Final = 40
_CUT_MARK: Final = "\n…[truncated]"
_IMAGE_LINE: Final = re.compile(r"^\[image: .*\]$")


def extracts(client_id: str) -> bool:
    """Whether a session of `client_id` is extracted: only when the server reads its
    `source:<client>` tag as a coding session's capture, as it reads the plugins', so
    the coding-session rules and LOOM_MEMORY_EXTRACT_SESSION_CAPTURES apply to it."""
    return is_coding_capture([f"source:{client_id}"])


def clip(text: str) -> str:
    """The plugins' `clip`: at most MAX_MESSAGE_CHARS characters, a cut text marked."""
    if len(text) <= MAX_MESSAGE_CHARS:
        return text
    return text[: MAX_MESSAGE_CHARS - 14].rstrip() + _CUT_MARK


def _text_bytes(content: str) -> int:
    """UTF-8 bytes of a turn's text, its image placeholder lines left out."""
    lines = [line for line in content.split("\n") if not _IMAGE_LINE.match(line)]
    return len("\n".join(lines).encode("utf-8"))


def _said_bytes(turns: Sequence[ExportTurn]) -> int:
    """UTF-8 bytes of the user and assistant text of `turns`."""
    return sum(_text_bytes(t.content) for t in turns if t.role in ("user", "assistant"))


def sent(turns: Sequence[ExportTurn]) -> bool:
    """Whether the plugins send a window of `turns`: MIN_TURNS turns or more, a user
    turn among them, and MIN_TEXT_BYTES of user and assistant text."""
    return (
        len(turns) >= MIN_TURNS
        and any(t.role == "user" for t in turns)
        and _said_bytes(turns) >= MIN_TEXT_BYTES
    )


@dataclass(frozen=True)
class Window:
    """One extraction call: its turns, and where the first and the last of them are in
    the session's turns."""

    turns: list[ExportTurn]
    first: int
    last: int


def _past(t: ExportTurn, cutoff: datetime | None) -> bool:
    """Whether turn `t` is older than the namespace's retention `cutoff`."""
    return cutoff is not None and t.ts is not None and t.ts < cutoff


def windows(
    turns: Sequence[ExportTurn], stored: Collection[str], cutoff: datetime | None
) -> list[Window]:
    """The extraction calls an import of `turns` makes: the turns it writes (their msg id
    not `stored` in the thread, and no older than the namespace's retention `cutoff`,
    which the server refuses), cut in order into windows of at most MAX_TURNS turns and
    MAX_TOTAL_CHARS characters of the text sent, each window the plugins would not send
    left out unless it is turns gained after stored ones (`_gained`). The turns are
    redacted already, so the sizes are those of the text sent."""
    groups: list[list[tuple[int, ExportTurn]]] = []
    chars = 0
    for i, t in enumerate(turns):
        if t.msg_id in stored or _past(t, cutoff):
            continue
        size = len(clip(t.content))
        if groups and len(groups[-1]) < MAX_TURNS and chars + size <= MAX_TOTAL_CHARS:
            groups[-1].append((i, t))
            chars += size
        else:
            groups.append([(i, t)])
            chars = size
    cut = [Window([t for _, t in g], g[0][0], g[-1][0]) for g in _last_sent(groups)]
    return [w for w in cut if sent(w.turns) or _gained(turns, w, stored, cutoff)]


def _gained(
    turns: Sequence[ExportTurn], window: Window, stored: Collection[str], cutoff: datetime | None
) -> bool:
    """Whether `window`, which the plugins would not send alone, holds turns a session
    gained after the ones an earlier run stored, enough to extract: its own text reaches
    MIN_TEXT_BYTES, and with the stored turns right before it, which ride as its context,
    it makes a window the plugins send. Left out, those turns would be written and never
    extracted, since a later run finds them stored, where the plugins hold such turns for
    their next window. The stored turns stay context, as the import cannot tell which of
    them an earlier window extracted, so a gain this leaves out (under MIN_TEXT_BYTES, or
    a session's first prompt alone) is never extracted."""
    lead: list[ExportTurn] = []
    for t in reversed(turns[max(0, window.first - MAX_CONTEXT_TURNS) : window.first]):
        if t.msg_id not in stored or _past(t, cutoff):
            break
        lead.insert(0, t)
    return _said_bytes(window.turns) >= MIN_TEXT_BYTES and sent([*lead, *window.turns])


def _fits(group: Sequence[tuple[int, ExportTurn]]) -> bool:
    return (
        len(group) <= MAX_TURNS and sum(len(clip(t.content)) for _, t in group) <= MAX_TOTAL_CHARS
    )


def _last_sent(groups: list[list[tuple[int, ExportTurn]]]) -> list[list[tuple[int, ExportTurn]]]:
    """`groups` with the boundary before the last one moved back as little as makes the
    last a window the plugins send, keeping the one before it sent and both within the
    limits. Without it the remainder of a long session (the 201st turn alone, or the
    turns after its last prompt) would be written and never extracted, since a rerun
    finds those turns stored. The plugins send a session's last turns, so they never
    leave such a remainder."""
    if len(groups) < 2 or sent([t for _, t in groups[-1]]):
        return groups
    before, last = groups[-2], groups[-1]
    for cut in range(len(before) - 1, 0, -1):
        moved = before[cut:] + last
        if not _fits(moved):
            break
        if sent([t for _, t in moved]) and sent([t for _, t in before[:cut]]):
            return [*groups[:-2], before[:cut], moved]
    return groups


def _message(t: ExportTurn) -> dict[str, str]:
    m = {"role": t.role, "content": clip(t.content), "msg_id": t.msg_id}
    if t.ts is not None:
        m["timestamp"] = t.ts.isoformat()
    return m


def window_body(
    identity: dict[str, str],
    *,
    session_id: str,
    turns: Sequence[ExportTurn],
    window: Window,
    tags: Sequence[str],
    cutoff: datetime | None,
) -> dict[str, Any]:
    """The `memory.set_from_messages` body of `window` of a session's `turns`: queued
    (`defer`), its facts declared `imported`, the turns before it riding as
    `last_messages` (none older than the retention `cutoff`, which are neither stored
    nor sent), and dated by its last turn. Never `proposed`, whatever the
    person's capture review switch says: before a held batch writes, the server rejects
    the writer's oldest waiting captures past its ceiling, and an import of many windows
    would push out the plugin's captures still waiting for review. The person ran the
    import after its dry run, and the facts are stored `imported`, below what the
    plugins' extraction stores."""
    context = turns[max(0, window.first - MAX_CONTEXT_TURNS) : window.first]
    before = [t for t in context if not _past(t, cutoff)]
    last = window.turns[-1].ts
    body: dict[str, Any] = {
        **identity,
        "session_id": session_id,
        "messages": [_message(t) for t in window.turns],
        "extra_tags": list(tags),
        "observation_date": last.date().isoformat() if last is not None else "",
        "source_class": "imported",
        "defer": True,
    }
    if before:
        body["last_messages"] = [_message(t) for t in before]
    return body
