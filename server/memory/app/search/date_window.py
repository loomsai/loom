"""`since` and `until`: a search serves only rows dated inside the window, a row's date
being its `valid_at` (when the fact or decision happened; a meeting decision's said time),
else its write time.

The fact leg narrows its scan to a superset of those rows by the search copy's dates
(`search_sql._build_where`); the other legs do not. The check here decides, on the head of
each row, before the page is cut, and `taken_up` makes it on the taken-up hits. It fails
closed: a hit that names no stored row (a chunk, digest, summary, computed row or shared
copy) is dropped while a window is set, and so is every row of a read that failed. A row
inside the window is stamped; `keep_stamped` serves no hit without the stamp, so a stage
that adds rows after the check cannot pass the window. A request whose rows the check
would drop by construction is refused instead (`refuse_combinations`).
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from typing import Any

from server.core.errors import ValidationError
from server.knowledge.domain.date_range import DateRange, date_range
from server.memory.api.models_search import MemorySearchInput, _MemorySearchHit
from server.memory.app.search.context import SearchContext
from server.memory.app.search.pg_validation import doc_key
from server.memory.app.search.review_filter import stored_row_hit
from server.memory.store.reads import row_dates
from server.memory.store.rows import IdentityKey
from server.observability import degradations

log = logging.getLogger(__name__)


def asked(input: Any) -> bool:
    """Whether a search names a window: `since`, `until` or both."""
    return getattr(input, "since", None) is not None or getattr(input, "until", None) is not None


def window(input: Any) -> DateRange | None:
    """The window a search names, as the statements bind it; None without one.
    DATE_RANGE_EMPTY for an `until` earlier than `since`."""
    return date_range(getattr(input, "since", None), getattr(input, "until", None))


def refuse_combinations(input: MemorySearchInput) -> None:
    """Refuse `until` earlier than `since` (DATE_RANGE_EMPTY), and by name the fields a
    window cannot hold beside it: the tiers, which place rows from outside the ranked pool
    after the check, and the shared scope, whose promoted rows carry no date it reads."""
    if window(input) is None:
        return
    refused = {
        "recent_first": input.recent_first > 0,
        "anchor_first": input.anchor_first > 0,
        'scope "shared"': input.scope == "shared",
    }
    for field, sent in refused.items():
        if sent:
            raise ValidationError(f"since and until cannot be combined with {field}")


def parked_window(input: Any) -> list[str | None] | None:
    """The window as a parked page stores it, `[since, until]` as the statements bind them
    (ISO 8601, naive UTC, null for an open side); None without one."""
    dated = window(input)
    if dated is None:
        return None
    return [None if at is None else at.isoformat() for at in (dated.since, dated.until)]


def _count(work: dict[str, Any], dropped: int) -> None:
    work["date_window_dropped"] = int(work.get("date_window_dropped", 0)) + dropped


async def keys_inside(input: Any, keys: Sequence[IdentityKey]) -> set[IdentityKey] | None:
    """Of `keys`, those whose head is dated inside the search's window, from one keyed read
    of (valid_at, created_at) under FINAL (`reads.row_dates`); a key with no head is not.
    None without a window, with no read. A failed read raises."""
    dated = window(input)
    if dated is None:
        return None
    dates = await row_dates(keys)
    return {
        key
        for key, (valid_at, created_at) in dates.items()
        if (at := valid_at or created_at) is not None and dated.holds(at)
    }


async def enforce_date_window(
    hits: list[_MemorySearchHit], input: Any, work: dict[str, Any]
) -> list[_MemorySearchHit]:
    """The hits dated inside [since, until], in order, each stamped `_in_window`: one
    `keys_inside` read for the whole list, each row keyed by its own namespace;
    `work["date_window_dropped"]` counts what was dropped. A read that fails drops every
    row and names `date_window_rows_dropped` in `degraded`."""
    keys: dict[int, IdentityKey] = {
        i: (input.org, *doc_key(hit, input.namespace))
        for i, hit in enumerate(hits)
        if stored_row_hit(hit)
    }
    inside: set[IdentityKey] | None = None
    if keys:
        try:
            inside = await keys_inside(input, sorted(set(keys.values())))
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — a failed date read must drop the rows, not serve them
            degradations.partial("memory.search", "date_window_rows_dropped", e)
            log.warning("memory.search: row dates unread, %d rows dropped", len(keys))
    kept = []
    for i, key in keys.items():
        if inside and key in inside:
            hits[i]._in_window = True
            kept.append(hits[i])
    _count(work, len(hits) - len(kept))
    return kept


def keep_stamped(ctx: SearchContext, hits: list[_MemorySearchHit]) -> list[_MemorySearchHit]:
    """`hits` without the rows the date check did not stamp, which a stage added after it
    ran; the parked tail and the reader's order lose them too."""
    kept = [h for h in hits if h._in_window]
    ctx.page_tail = [h for h in ctx.page_tail if h._in_window]
    ctx.reader_order = [h for h in ctx.reader_order if h._in_window]
    if dropped := len(hits) - len(kept):
        _count(ctx.actual_work, dropped)
    return kept
