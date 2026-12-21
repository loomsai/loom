"""The retention of conversation message heads under the Postgres authority: a head and
its projection rows leave once `loom.conversations` holds no row of their message
(docs/architecture/storage-layout.md, "Conversation state").

A round walks the namespaces that hold a head or a projection row, across as many passes
as it needs, and a new one starts a day after the last began, so the projection takes one
coalesced `DELETE` a day. When it began is kept under its own key of the worker's cursor;
what it collected lives in its process, so a restart or a hand-over to another process
loses those entries, and the next round collects them again.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from server.core.ch import sequential_reads
from server.core.ch_params import chunks_multi, rendered_width
from server.core.datetimes import as_aware_utc
from server.knowledge.app import thread_retention
from server.knowledge.store import pg_conversation_states as states
from server.workers import pass_context

# The round's key in the retention worker's cursor: when it began, in epoch seconds.
KEY = "message_heads"
# Rows past their window cost only storage, so rounds start a day apart.
# not a setting: a daily round bounds the projection to one coalesced mutation a day
_ROUND_S = 86_400

# Seams for the tests: the budget's clock and the wall clock.
_clock = time.monotonic
_now = time.time

_NEXT_PROJECTED = """
SELECT org, namespace FROM loom.conversation_states
WHERE org > {org:String} OR (org = {org:String} AND namespace > {ns:String})
ORDER BY org, namespace LIMIT 1
"""

# The oldest projection row and the oldest turn below the window's cutoff.
_OLDEST = """
SELECT
    (SELECT minOrNull(ts) FROM loom.conversation_states
     WHERE org = {org:String} AND namespace = {ns:String} AND ts < {c0:DateTime64(3, 'UTC')})
        AS state,
    (SELECT minOrNull(ts) FROM loom.conversations
     WHERE org = {org:String} AND namespace = {ns:String} AND ts < {c0:DateTime64(3, 'UTC')})
        AS turn
"""

# Each swept namespace's rows below its cutoff and clock, both looked up by `transform`;
# the constant bound, the newest cutoff, leaves the newer months unread.
_DELETE = """
DELETE FROM loom.conversation_states
WHERE (org, namespace) IN {pairs:Array(Tuple(String, String))}
  AND ts < {newest:DateTime64(3, 'UTC')}
  AND ts < transform((org, namespace), {pairs:Array(Tuple(String, String))},
                     {cs:Array(DateTime64(3, 'UTC'))}, toDateTime64(0, 3, 'UTC'))
  AND version < transform((org, namespace), {pairs:Array(Tuple(String, String))},
                          {vs:Array(UInt64)}, toUInt64(0))
SETTINGS lightweight_deletes_sync = 2
"""


@dataclass
class Swept:
    org: str
    namespace: str
    # The oldest turn the namespace holds below its cutoff, else the cutoff.
    before_ts: datetime
    # The Postgres clock read before `before_ts`.
    before_version: int


@dataclass
class _Round:
    began: int
    # The last namespace visited; None once the round went over every one.
    after: tuple[str, str] | None = ("", "")
    swept: list[Swept] = field(default_factory=list)


_round: _Round | None = None


def _began() -> int | None:
    """When the last round began, from the worker's cursor; None for none, or a cursor this
    build cannot read."""
    try:
        return int(pass_context.resume_key(KEY))
    except (TypeError, ValueError):
        return None


async def _next_namespace(ch: Any, after: tuple[str, str]) -> tuple[str, str] | None:
    """The first namespace past `after` holding a head or a projection row: a projected
    tombstone outlives its head."""
    row = await ch.query_one(_NEXT_PROJECTED, params={"org": after[0], "ns": after[1]})
    projected = None if row is None else (str(row["org"]), str(row["namespace"]))
    held = await states.next_namespace(after)
    return min((ns for ns in (projected, held) if ns is not None), default=None)


async def _visit(ch: Any, org: str, namespace: str, days: int, now: float) -> Swept | None:
    """The namespace's entry of the round; None when its window is unset or neither store
    holds a row older than its cutoff."""
    if days <= 0:
        return None
    c0 = datetime.fromtimestamp(now, UTC) - timedelta(days=days)
    v0 = await states.clock_us()
    held = await states.oldest(org, namespace)
    with sequential_reads():
        params = {"org": org, "ns": namespace, "c0": c0.replace(tzinfo=None)}
        row = await ch.query_one(_OLDEST, params=params) or {}
    cutoff = as_aware_utc(row.get("turn")) or c0
    # While the turns' TTL lags, the oldest turn can hold the cutoff below every row.
    oldest = [as_aware_utc(at) for at in (held, row.get("state"))]
    if not any(at is not None and at < cutoff for at in oldest):
        return None
    return Swept(org, namespace, cutoff, v0)


async def _finish(ch: Any, swept: list[Swept], batch: int) -> int:
    """Delete the round's rows: the projection's in as few statements as the bound lists
    allow, then the heads, namespace by namespace. Returns the heads deleted."""

    def widths(s: Swept) -> tuple[int, int, int]:
        cutoff = s.before_ts.replace(tzinfo=None)
        return (
            rendered_width((s.org, s.namespace)),
            rendered_width(cutoff),
            rendered_width(s.before_version),
        )

    for part in chunks_multi(swept, widths=widths):
        cutoffs = [s.before_ts.replace(tzinfo=None) for s in part]
        await ch.execute(
            _DELETE,
            params={
                "pairs": [(s.org, s.namespace) for s in part],
                "newest": max(cutoffs),
                "cs": cutoffs,
                "vs": [s.before_version for s in part],
            },
        )
    deleted = 0
    for s in swept:
        while True:
            pass_context.check_stop()
            n = await states.delete_older(
                s.org,
                s.namespace,
                before_ts=s.before_ts,
                before_version=s.before_version,
                limit=batch,
            )
            deleted += n
            if n < batch:
                break
    return deleted


async def walk(ch: Any, *, batch: int, until: float) -> thread_retention.Expired:
    """Visit namespaces from where the last pass stopped until the clock passes `until`;
    at the round's end, delete what it collected."""
    global _round
    now = _now()
    began = _began()
    if _round is not None and _round.began != began:
        _round = None  # a round another process began since: this one's entries go
    out = thread_retention.Expired()
    if _round is None or _round.after is None:
        if began is not None and now - began < _ROUND_S:
            return out
        _round = _Round(began=int(now))
        pass_context.set_cursor_key(KEY, _round.began)
    current = _round
    window = await thread_retention.windows(ch)
    if window is None:
        current.after, current.swept = None, []  # every row is kept
        return out
    while current.after is not None and _clock() < until:
        pass_context.check_stop()
        ns = await _next_namespace(ch, current.after)
        if ns is None:
            out.deleted = await _finish(ch, current.swept, batch)
            current.after, current.swept = None, []
            break
        entry = await _visit(ch, *ns, window(*ns), now)
        if entry is not None:
            current.swept.append(entry)
        current.after = ns
    out.part_way = current.after is not None
    return out
