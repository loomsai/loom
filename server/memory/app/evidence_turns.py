"""memory.evidence's turn rows and the recorded turn each one opens.

An extracted turn's evidence row holds the request's session_id, which is the thread id a
plugin records the session under in Conversations, and its metadata `msg_id` names the turn
in that thread. A link is served only for a live thread in the caller's session reach, and
a turn id only for a live message in it, so an item never names a conversation the caller
cannot open.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

from server.core.naming import named
from server.identity.domain.read_scope import ReadFilters
from server.knowledge.app.conversations import readable_turns
from server.knowledge.app.session_reach import session_reach
from server.knowledge.domain.session_reach import Reach
from server.memory.api.models_lifecycle import MemoryEvidenceInput
from server.memory.store import reads as memory_reads
from server.observability import degradations

log = logging.getLogger(__name__)


def _turn(row: dict[str, Any]) -> tuple[str, str]:
    """The thread and the turn an evidence row names ("" for none)."""
    return str(row.get("ev_session") or ""), str(row.get("turn_id") or "")


async def _reach(input: MemoryEvidenceInput, scope: ReadFilters) -> Reach | Exception | None:
    """The caller's session reach in the namespace, or the error that kept it from being
    read, which matters only if a row names a thread; None under a scope bounded below the
    namespace, which opens no conversation."""
    if scope.narrowed:
        return None
    try:
        return await session_reach(input.org, [input.namespace])
    except Exception as e:  # noqa: BLE001 — a failed reach read must not fail the rows read beside it
        return e


def _unlinked(e: Exception) -> None:
    """No item gets a link: a turn link is a hint, and the excerpts are still served."""
    log.warning("memory.evidence: turn links unread: %s: %s", type(e).__name__, e)
    degradations.partial("memory.evidence", "turn_links_unread", e)


async def evidence_rows(
    ch: Any, input: MemoryEvidenceInput, ids: list[str], scope: ReadFilters
) -> dict[str, dict[str, Any]]:
    """The live evidence rows of `ids` by id, each with the `thread_id` and `msg_id` it
    opens ("" for none)."""
    if not ids:
        return {}
    # The reach is read beside the rows, so the turn read is the only read the links add
    # to the op's wait.
    rows, reach = await asyncio.gather(
        memory_reads.evidence_turn_rows(ch, input.org, input.namespace, ids, scope),
        _reach(input, scope),
    )
    asked: dict[str, set[str]] = {}
    for thread, turn in map(_turn, rows):
        if named(thread):  # the identity default '-' names no thread
            turns = asked.setdefault(thread, set())
            if turn:
                turns.add(turn)
    live: dict[str, set[str]] = {}
    if asked and isinstance(reach, Exception):
        _unlinked(reach)
    elif asked and reach is not None:
        try:
            live = await readable_turns(input.org, input.namespace, asked, scope, reach)
        except Exception as e:  # noqa: BLE001 — a turn link is a hint; the excerpts are still served
            _unlinked(e)
    for r in rows:
        thread, turn = _turn(r)
        opened = live.get(thread)
        r["thread_id"] = thread if opened is not None else ""
        r["msg_id"] = turn if opened and turn in opened else ""
    return {str(r.get("eid")): r for r in rows}


def item_fields(ev: dict[str, Any]) -> dict[str, Any]:
    """The `MemoryEvidenceItem` link fields of a row `evidence_rows` returned, or of `{}`
    for a link whose evidence row is not readable. `recorded` is served only for a turn
    whose capture named a session: a sessionless capture, another source (a derived item's
    memory) or an unread row has no conversation to say anything of."""
    thread = str(ev.get("thread_id") or "")
    return {
        "thread_id": thread,
        "msg_id": str(ev.get("msg_id") or ""),
        "recorded": bool(thread) if named(ev.get("ev_session")) else None,
    }
