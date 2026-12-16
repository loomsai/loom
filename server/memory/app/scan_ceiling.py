"""The scope-size flag: a namespace whose vectors pass `namespace_scan_ceiling_rows` is past
the size its exact vector scan is sized for (about a million rows), and a `memory.set` or a
`memory.bulk_set` into it says so on `degraded` (`namespace_over_scan_ceiling`). A flag, not
a bound: the write is stored, and a merge, which stores nothing, is not flagged.

The note rides the request's `degraded`, so an op that writes through either path
(`memory.pin`, `memory.move`, a procedure save, `memory.set_from_messages`, ...) carries it
too: the namespace it wrote into is past what its search is sized for.

The write never waits for the count. Each process keeps the namespace's count for
`namespace_scan_size_ttl_s`; a write that finds none, or an expired one, starts a refresh
beside its answer and is judged on what was kept: an expired count until the new one lands,
nothing when there is none yet (after a start, or once the namespace's count was evicted).
At most `namespace_scan_size_max_counts` counts run at once per process; a write that finds
that many running skips its refresh. `namespace.audit` reports the same ceiling from the
same count (`vector_rows`, finding `namespace_over_scan_ceiling`).

The same count bounds a memory.search or memory.search_trace that reads the whole
namespace: past `search_scope_ceiling_rows` it answers 422 SCOPE_TOO_LARGE (`refuse_search`).
The search never waits for the count either, so a process's first such search, or one after
a failed count, serves. A search with `namespace_scope: taken_up` that reads its namespaces
whole leaves a taken-up namespace past the same ceiling unread, on the same kept count
(`past_search_ceiling`).

The same count sizes one read (`past_rows`): a bm25_hybrid search that reads whole a
namespace past `memory_search_bm25_codes_min_rows` takes its fact rows codes first, where
that table's fact reads are codes first (`_neighbours_from_codes`). It is judged on the
kept count too, so a process's first such search, or one after a failed count, reads as
one of a smaller namespace."""

from __future__ import annotations

import asyncio
import functools
import logging
import math
import time
from typing import Any

from server.auth.context import org_quota_key
from server.core.background import detached_task
from server.core.ch import set_query_tag, set_quota_key
from server.core.errors import ScopeTooLargeError
from server.core.ttl_cache import TtlCache
from server.memory.store import embeddings
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

# (org, namespace) -> (counted at on the monotonic clock, vector rows). A count past its TTL
# still answers while it is counted again, so an entry has no expiry.
_counts: TtlCache[tuple[str, str], tuple[float, int]] = TtlCache(
    math.inf,
    name="memory.scan_counts",
    maxsize=lambda: settings.namespace_scan_size_max_namespaces,
)
# The refreshes running, one per (org, namespace).
_refreshing: dict[tuple[str, str], asyncio.Task[None]] = {}


def reset() -> None:
    _counts.clear()
    for task in _refreshing.values():
        task.cancel()
    _refreshing.clear()


async def vector_rows(org: str, namespace: str, *, ch: Any = None) -> int:
    """The namespace's vector rows its exact scan reads (`namespace_vector_rows`); the audit
    reads it here, as the identity package may not import the memory store."""
    return await embeddings.namespace_vector_rows(org, namespace, ch=ch)


async def refresh(org: str, namespace: str) -> None:
    """Count the namespace's vector rows again and keep the count. A failed count is kept as
    0, which clears the flag for a TTL and has `past_rows` answer no, so the read it sizes
    is exact for that TTL: the flag is advisory, and a failing ClickHouse is not asked
    again at once."""
    key = (org, namespace)
    set_query_tag("memory.scan_ceiling_count")
    set_quota_key(org_quota_key(org))
    try:
        rows = await vector_rows(org, namespace)
    except Exception as e:  # noqa: BLE001 — an advisory count must not fail anything
        log.warning("scan ceiling count %s/%s failed: %s", org, namespace, e)
        rows = 0
    _keep(key, rows)


def _keep(key: tuple[str, str], rows: int) -> None:
    _counts.put(key, (time.monotonic(), rows))


def _refreshed(key: tuple[str, str], task: asyncio.Task[None]) -> None:
    # Only this task's entry: one started after a `reset()` keeps its own.
    if _refreshing.get(key) is task:
        del _refreshing[key]


def _kept_rows(org: str, namespace: str) -> int | None:
    """The kept count of the namespace's vector rows, or None when there is none yet;
    refresh a missing or expired count beside the answer."""
    key = (org, namespace)
    kept = _counts.get(key)
    stale = kept is None or time.monotonic() - kept[0] >= settings.namespace_scan_size_ttl_s
    if (
        stale
        and key not in _refreshing
        and len(_refreshing) < settings.namespace_scan_size_max_counts
    ):
        # Shared by every caller of the namespace: no caller's context, charged to the org.
        task = detached_task(refresh(org, namespace), name="scan-ceiling-count")
        _refreshing[key] = task
        task.add_done_callback(functools.partial(_refreshed, key))
    return None if kept is None else kept[1]


def past_rows(org: str, namespace: str, rows: int) -> bool:
    """Whether the kept count of the namespace's vector rows is past `rows`, for a search
    that sizes a read by it. False with `rows` at 0 or under and with no count yet; a
    missing or expired count is refreshed beside the answer."""
    if rows <= 0:
        return False
    kept = _kept_rows(org, namespace)
    return kept is not None and kept > rows


def flag_write(org: str, namespace: str) -> None:
    """Note `namespace_over_scan_ceiling` on this write's `degraded` when the kept count of
    the namespace's vector rows is past the ceiling."""
    ceiling = int(settings.namespace_scan_ceiling_rows)
    if ceiling <= 0:
        return
    rows = _kept_rows(org, namespace)
    if rows is not None and rows > ceiling:
        degradations.partial(
            "memory.search",
            "namespace_over_scan_ceiling",
            f"the namespace is past {ceiling} vector rows; its exact scan slows",
        )


def _past_search_ceiling(org: str, namespace: str) -> tuple[int, int] | None:
    """The kept count of the namespace's vector rows and `search_scope_ceiling_rows` when
    the count is past the ceiling; None with the ceiling off or no count yet."""
    ceiling = int(settings.search_scope_ceiling_rows)
    if ceiling <= 0:
        return None
    rows = _kept_rows(org, namespace)
    return (rows, ceiling) if rows is not None and rows > ceiling else None


def past_search_ceiling(org: str, namespace: str) -> bool:
    """Whether the kept count of the namespace's vector rows is past
    `search_scope_ceiling_rows`, for a read beside a search that leaves such a namespace
    out; no count yet reads it."""
    return _past_search_ceiling(org, namespace) is not None


def refuse_search(org: str, namespace: str) -> None:
    """Raise SCOPE_TOO_LARGE when the kept count of the namespace's vector rows is past
    `search_scope_ceiling_rows`. The caller decides that its search reads the whole
    namespace; no count yet serves."""
    past = _past_search_ceiling(org, namespace)
    if past is not None:
        rows, ceiling = past
        raise ScopeTooLargeError(
            f"The namespace holds more than {ceiling:,} vector rows, too many to search whole. "
            "Narrow the search with read_scope (own_user with user_id, own_session with "
            "session_id), user_id, session_id or session_ids, or an agent under scope private.",
            field="read_scope",
            vector_rows=rows,
            ceiling=ceiling,
        )
