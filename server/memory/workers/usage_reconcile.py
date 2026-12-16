"""Usage reconcile walk: under the Postgres memory authority, raises the counter rows the
usage fold passed short of their totals.

The fold reads a usage total once, from a watermark that trails its reads by
`usage_fold_visibility_lag_seconds`. A totals row a ClickHouse replica shows later than
that is behind the watermark when it appears, and memory.get, memory.bulk_get and
memory.list by score serve its memory's counter row short until the memory's next event.
The walk repairs those rows (docs/architecture/memory-architecture.md, "Repair walks").

It walks `loom.memory_usage_totals` one org and one slice of its keys `(namespace,
memory_id)` a step, and checks the memories whose newest totals row was stamped in
[since, upto), both fixed when the walk starts. `upto` is the fold's saved cursor: a row
stamped before it is behind the fold's watermark, a row at or after it is still the
fold's to read, so ordinary fold lag is neither repaired nor counted. `since` is the
previous walk's start or `upto`, whichever is earlier, less one interval, so a row that
appeared up to one interval late is checked by this walk or the next, however long a walk
takes.

Each slice's totals become counter targets by the fold's own rules (`usage_fold._counters`),
sent a chunk at a time to `pg_memory.fold_usage`, which writes only the counter rows that
are short. `raised` in the pass outcome counts the rows written.

The cursor on the worker's status row is `[started, since, upto, org, namespace, mid]`
while the walk is inside an org (every key up to that one is done), `[started, since,
upto, org]` once the org is finished or passed over, `[started, since, upto]` once the
walk ended, and '' or `[]` for no walk. Nothing is saved before a new walk's first step
lands, so a walk interrupted before it starts again from the same ended walk. A text past
the status row's limit stays in the process, which goes on from its own position.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from server.core import org_registry
from server.core.datetimes import UNIX_EPOCH
from server.memory.store import usage as usage_store
from server.memory.store.usage import UsageKey
from server.memory.workers import usage_fold
from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER = "usage_reconcile"

_now = time.time  # the seam the tests replace


@dataclass(frozen=True)
class Position:
    """A walk that began at `started` (Unix seconds) over the memories whose newest totals
    row was stamped in [since, upto). It has finished every key up to `key` in `org`, the
    whole of `org` when `key` is None, no org yet when `org` is '', and every org (the walk
    ended) when `org` is None."""

    started: int
    since: int
    upto: int
    org: str | None = ""
    key: UsageKey | None = None


def cursor_text(position: Position) -> str:
    """The cursor as the status row stores it (the module docstring's forms). A walk with
    no org yet is never stored."""
    parts: list[object] = [position.started, position.since, position.upto]
    if position.org:
        parts.append(position.org)
        if position.key is not None:
            parts += list(position.key)
    return json.dumps(parts, ensure_ascii=False, separators=(",", ":"))


def parse_cursor(text: str) -> Position | None:
    """The position `text` stores; None for no walk. Raises ValueError for a text
    `cursor_text` did not write."""
    if text in ("", "[]"):
        return None
    parts = json.loads(text)
    if not isinstance(parts, list) or len(parts) not in (3, 4, 6):
        raise ValueError(f"not a usage reconcile cursor: {text[:80]!r}")
    stamps, names = parts[:3], parts[3:]
    if not all(type(s) is int for s in stamps) or not all(isinstance(n, str) for n in names):
        raise ValueError(f"not a usage reconcile cursor: {text[:80]!r}")
    started, since, upto = stamps
    if not names:
        return Position(started, since, upto, None)
    key = (names[1], names[2]) if len(names) == 3 else None
    return Position(started, since, upto, names[0], key)


# The exact position this process reached, and the cursor text it left beside it: a text
# too long for the status row is not stored, and the process goes on from its own.
_exact: Position | None = None
_left: str | None = None


def reset() -> None:
    """Forget the process's position (boot state). Test hook."""
    global _exact, _left
    _exact = None
    _left = None


def _carried() -> str:
    """The cursor the next pass resumes from: the one this pass left, else the one it
    resumed from."""
    ctx = pass_context.current()
    return ctx.cursor if ctx is not None and ctx.cursor else pass_context.resume_cursor()


def _position() -> Position | None:
    text = _carried()
    if _left is not None and text == _left:
        return _exact
    try:
        return parse_cursor(text)
    except ValueError:
        log.warning("usage reconcile: cursor %r not readable; a new walk starts", text[:80])
        return None


def _hold(position: Position, *, store: bool) -> None:
    """Keep `position` as this process's own, and leave it as the cursor when `store` and
    its text fits the status row."""
    global _exact, _left
    text = cursor_text(position)
    if store and len(text) <= pass_context.MAX_CURSOR:
        pass_context.set_cursor(text)
    _left = _carried()
    _exact = position


def _at(seconds: int) -> datetime:
    return datetime.fromtimestamp(seconds, UTC)


async def _fold_cursor() -> int | None:
    """The second the fold's saved cursor starts at, None when it saved none or the status
    read failed: a row stamped before it is behind the fold's watermark."""
    from server.workers import status_store

    saved = usage_fold.parse_saved_cursor(await status_store.resume_cursor("usage_fold"))
    if saved is None or saved[0] <= UNIX_EPOCH:
        return None
    return int(saved[0].timestamp())


async def _raise(org: str, totals: list[dict[str, Any]], outcome: dict[str, int]) -> None:
    """Send `fold_usage` the slice's targets a chunk at a time."""
    from server.memory.store import pg_memory

    for part in usage_fold._chunks(totals, usage_fold.WRITE_CHUNK_ROWS):
        targets = [
            (org, str(r["namespace"]), str(r["mid"]), *usage_fold._counters(r)) for r in part
        ]
        outcome["checked"] += len(targets)
        outcome["raised"] += await pg_memory.fold_usage(targets)


async def _step(position: Position, refused: list[str], outcome: dict[str, int]) -> Position:
    """Take the walk one step on from `position`: a slice of the org it is inside, else of
    the next org; an org that takes no work is passed over."""
    if position.key is not None and position.org:
        org, after = position.org, position.key
    else:
        next_org = await usage_store.next_usage_org(position.org or "")
        if next_org is None:
            ended = replace(position, org=None, key=None)
            _hold(ended, store=True)
            return ended
        org, after = next_org, None
    if not org_registry.takes_work(org, refused):
        passed = replace(position, org=org, key=None)
        _hold(passed, store=True)
        return passed
    if after is None:
        outcome["orgs"] += 1
    end = await usage_store.usage_slice_end(org, after, rows=settings.usage_reconcile_slice_rows)
    totals = await usage_store.usage_slice_totals(
        org, after, end, since=_at(position.since), before=_at(position.upto)
    )
    await _raise(org, totals, outcome)
    outcome["slices"] += 1
    moved = replace(position, org=org, key=end)
    _hold(moved, store=True)
    return moved


async def run_pass() -> dict[str, int]:
    """Go on with the walk from its cursor until the fold's pass budget is spent (checked
    after each step, so a tick takes at least one) or the walk ends; start the next walk
    once the interval since the last one started has run."""
    with record_pass(WORKER) as rec:
        outcome = {"orgs": 0, "slices": 0, "checked": 0, "raised": 0}
        rec.outcome = outcome
        position = _position()
        interval = int(settings.usage_reconcile_interval_seconds)
        now = int(_now())
        if position is None or position.org is None:
            if position is not None and now - position.started < interval:
                pass_context.mark_idle()
                return outcome
            upto = await _fold_cursor()
            if upto is None:
                log.info("usage reconcile: the usage fold saved no cursor yet; no walk")
                return outcome
            since = (upto if position is None else min(position.started, position.upto)) - interval
            position = Position(now, since, upto)
            _hold(position, store=False)
        refused = await org_registry.work_refused()
        if refused is None:
            return outcome
        until = time.monotonic() + float(settings.memory_usage_fold_pass_time_budget_s)
        while position.org is not None:
            pass_context.check_stop()
            position = await _step(position, refused, outcome)
            if time.monotonic() >= until:
                break
        log.info("usage reconcile pass: %s", outcome)
        return outcome


__all__ = ["Position", "cursor_text", "parse_cursor", "reset", "run_pass"]
