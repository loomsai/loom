"""memory.recall handler — the raw turns, by text and by time.

The turns are session search's evidence leg (`server.knowledge.app.evidence_recall`): BM25
over the kept turns with the evidence corpus's word statistics, inside the caller's session
reach and the namespace's retention window, each turn once however many extraction windows
kept it."""

from __future__ import annotations

from contextlib import nullcontext
from typing import Any

from fastapi import HTTPException

from server.core import bm25
from server.core.ch import sequential_reads
from server.core.cursors import decode_cursor, encode_cursor
from server.core.errors import AuthInsufficientError
from server.core.naming import named
from server.knowledge.app.evidence_recall import recall_page
from server.knowledge.app.session_reach import session_reach
from server.memory.api.models_temporal import MemoryRecallInput, MemoryRecallOutput, _RecallTurn
from server.memory.domain import recall as svc
from server.observability import degradations


def _session_read(thread: str, scoped: MemoryRecallInput) -> str | None:
    """The session the read is bound to: `thread`, else the request's own. Under
    own_session, `thread` may not name another session."""
    own = named(scoped.session_id)
    sid = thread or own
    if scoped.read_scope == "own_session" and sid != own:
        raise AuthInsufficientError("read_scope=own_session reads only the request's session_id")
    return sid


async def handle_memory_recall(input: MemoryRecallInput) -> MemoryRecallOutput:
    from server.auth.context import current_auth
    from server.identity.domain.read_scope import pin_read_filters
    from server.memory.store import read_your_writes_enabled

    # The words the evidence index holds: 3 bytes or more.
    tokens = bm25.floor_tokens(svc.query_tokens(input.query))
    if not tokens and input.since is None and input.until is None and not input.thread:
        raise HTTPException(
            status_code=400,
            detail={
                "code": "RECALL_REQUIRES_FILTER",
                "message": (
                    "Provide a query with at least one non-stop-word token of 3 or more "
                    "characters, a since/until window, or a thread (session) to scope the read"
                ),
            },
        )

    # Read scope: the token's ceiling narrows the request; a pinned token never reads another
    # user's turns.
    scoped, _ = pin_read_filters(input, current_auth())
    order = svc.resolve_order(input.order, tokens)

    cursor: tuple[Any, str] | None = None
    if input.cursor and order == "recent":
        try:
            cursor = decode_cursor(input.cursor)
        except Exception:  # noqa: BLE001 — any bad cursor is a 400
            raise HTTPException(
                status_code=400,
                detail={"code": "BAD_CURSOR", "message": "cursor is not one this op issued"},
            ) from None

    # The token's session bound refuses before anything is read.
    session_id = _session_read(input.thread, scoped)
    reach = await session_reach(input.org, [input.namespace])
    scope = sequential_reads() if read_your_writes_enabled() else nullcontext()
    with scope:
        rows, total = await recall_page(
            org=input.org,
            namespace=input.namespace,
            reach=reach,
            tokens=tokens,
            match=input.match,
            since=input.since,
            until=input.until,
            agent=None if input.agent in ("*", "-") else input.agent,
            session_id=session_id,
            role=input.role or None,
            user_id=named(scoped.user_id),
            order=order,
            limit=input.top_k + 1,
            offset=input.offset,
            cursor=cursor,
        )
    page, more = svc.page_rows(list(rows or []), input.top_k)

    turns: list[_RecallTurn] = []
    chars = 0
    for r in page:
        content = str(r.get("content") or "")
        truncated = len(content) > input.max_chars
        shown = content[: input.max_chars]
        chars += len(shown)
        turns.append(
            _RecallTurn(
                evidence_id=str(r.get("eid") or ""),
                session_id=str(r.get("session_id") or ""),
                role=str(r.get("said") or ""),
                actor=str(r.get("actor") or ""),
                observed_at=str(r.get("observed") or "")[:19],
                content=shown,
                truncated=truncated,
                matched_tokens=int(r.get("matched") or 0),
            )
        )

    next_cursor = ""
    next_offset = -1
    if more and page:
        if order == "recent":
            last = page[-1]
            try:
                from datetime import datetime

                ts = datetime.fromisoformat(str(last.get("observed"))[:19])
                next_cursor = encode_cursor(ts, str(last.get("eid") or ""))
            except Exception as exc:  # noqa: BLE001 — the last page has no cursor
                degradations.partial("memory.recall", "next_cursor_dropped", exc)
                next_cursor = ""
        else:
            next_offset = int(input.offset) + len(page)

    return MemoryRecallOutput(
        turns=turns,
        total_matched=total,
        returned=len(turns),
        has_more=more,
        next_cursor=next_cursor,
        next_offset=next_offset,
        order=order,
        query_tokens=tokens,
        tokens_returned=chars // 4,
    )
