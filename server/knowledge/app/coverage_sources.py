"""The sources a read drew on and how current each one's copy is, for its coverage.

Each namespace's active sources and their stored sync states are read together, each
source is judged once (`sync_health.health_rows`, with the sync intervals as they
are then), and the judged sources are kept by this process for
`runtime_overrides_refresh_seconds`, keyed by org and namespace, so a warm search reads
nothing; a namespace with no source keeps an empty entry. The reads are those of
`NamespaceReads`, as `copy_freshness` reads its stamps: one at a time per namespace,
joined by a search that misses the namespace while it runs, and left running by a search
that stops waiting for it, so it fills the cache. A worker turn that verifies its source
drops the namespace's entry (`forget`). A search whose read fails or finds more than
`SOURCE_READ_ROWS` sources, or that answered `GRACE_S` before the read did, or nearer its
own deadline, answers `SourcesUnread`: the caller then reports its documents leg partly
searched (`sources_unread`), never a source as current. A failed read is logged once,
and a read past the bound is kept as long as a listing for the namespaces it read
(`_over_bound`), so the searches that would send it again answer unread without it.
`live_sources` answers the source ids of the same read, so a search that labels its hits
by their sources' cards reads the sources once.

A source shown to every reader of its namespace is listed under its name. A mirrored
source is listed when the request reads its mirror (`ReadPlan.searched_sources`): for
every viewer of the namespace a shared source's, for its owner alone a worker source's,
and a connected or crawled source's while its owner's or operator's authority holds. The
listing is per source, as `knowledge.source.list` names every source of the namespace: a
viewer whose access list admits none of a mirrored source's copies is still told the
source's state, since its mirror was searched for them and the answer's completeness
rests on it.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from datetime import datetime

from server.auth.context import org_quota_key
from server.core.ch import set_query_tag, set_quota_key
from server.core.datetimes import utc_now
from server.core.error_summary import error_summary
from server.core.logging_config import log_value, request_id_var
from server.core.naming import is_reserved_name
from server.core.read_envelope import SourceCoverage, SourceState
from server.core.ttl_cache import TtlCache
from server.knowledge.app.namespace_reads import NamespaceReads
from server.knowledge.app.sync_health import health_rows
from server.knowledge.domain.sources import NAMESPACE_ACCESS
from server.knowledge.store import sources as store
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class SourcesUnread:
    """The source states could not be read."""

    error: BaseException


class SourcesOverBound(RuntimeError):
    """One read found more active sources than it may return."""

    def __init__(self) -> None:
        super().__init__("active sources over the read's bound")


# What `coverage_sources` answers.
Sources = list[SourceCoverage] | SourcesUnread


@dataclass(frozen=True, slots=True)
class _Listed:
    """A source of a namespace as it was judged when read: what the listing filter
    compares and what the coverage lists."""

    source_id: str
    # Shown to every reader of its namespace; else listed only to a request that
    # searches its mirror.
    shown_to_all: bool
    name: str
    kind: str
    state: SourceState
    last_synced_at: datetime | None
    lag_bound_s: int | None


# What one read answers: the judged sources of each namespace it read.
_Read = dict[str, tuple[_Listed, ...]]

_cache: TtlCache[tuple[str, str], tuple[_Listed, ...]] = TtlCache(
    lambda: float(settings.runtime_overrides_refresh_seconds),
    name="knowledge.coverage_sources",
    maxsize=10_000,
)
# The query tag of the reads, followed by the id of the request that started them.
_TAG = "knowledge.coverage_sources"
_reads = NamespaceReads(_cache, name=_TAG)
# The namespace sets whose read found more than `SOURCE_READ_ROWS` sources, kept as long
# as a namespace's sources, so a search that would send the same read answers unread
# without it. Keyed by the set read: one of its namespaces alone may be under the bound.
_over_bound: TtlCache[tuple[str, frozenset[str]], bool] = TtlCache(
    lambda: float(settings.runtime_overrides_refresh_seconds),
    name="knowledge.coverage_sources_over_bound",
    maxsize=1_000,
)
# Sources one read returns; a read that finds more is a failed read.
SOURCE_READ_ROWS = 10_000  # not a setting: a bound on one statement
# How long a search that answered waits for the source states read beside it.
GRACE_S = 0.1  # not a setting: what a slow state read may add to a search


def forget(org: str, namespace: str) -> None:
    """Drop the namespace's judged sources, and keep nothing of a read of them in flight:
    the next search reads the store."""
    _reads.forget(org, namespace)


def reset() -> None:
    """Tests only."""
    _reads.clear()


async def beside[T](
    work: Awaitable[T],
    org: str,
    namespaces: Sequence[str],
    *,
    mirrors: Mapping[tuple[str, str], str] | None = None,
    left: Callable[[], float] | None = None,
) -> tuple[T, Sources]:
    """What `work` answers and the `coverage_sources` of `namespaces`, read while it
    runs. Once `work` answers, the read has `GRACE_S` more, and no more than what
    `left()` gives, the seconds left before the caller's deadline; past that the search
    answers `SourcesUnread`, so the states add at most that to a search, never cost it
    its answer, and the read runs on to fill the cache for the next one. `work` raising
    stops the wait, not the read."""
    sources = asyncio.ensure_future(coverage_sources(org, namespaces, mirrors=mirrors))
    try:
        found = await work
        grace = GRACE_S if left is None else max(0.0, min(GRACE_S, left()))
        try:
            return found, await asyncio.wait_for(sources, grace)
        except TimeoutError as e:
            return found, _unread(e)
    finally:
        if not sources.done():
            sources.cancel()
            with suppress(asyncio.CancelledError):
                await sources


async def coverage_sources(
    org: str,
    namespaces: Sequence[str],
    *,
    mirrors: Mapping[tuple[str, str], str] | None = None,
) -> Sources:
    """The active sources of `namespaces` with their sync states, those that are not
    current first, then by name. `mirrors` is the request's discovery scope
    (`{(mirror, source id): namespace}`): a mirrored source is listed only when it is
    there. Never raises: a failed read answers `SourcesUnread` and is noted
    `coverage_sources_unread`."""
    asked = _asked(namespaces)
    try:
        found = await _judged(org, asked)
    except Exception as e:  # noqa: BLE001 — unread source states leave the leg partial, never fail the read
        return _unread(e)
    searched = {(namespace, source) for (_mirror, source), namespace in (mirrors or {}).items()}
    listed = [
        SourceCoverage(
            name=src.name,
            kind=src.kind,
            state=src.state,
            last_synced_at=src.last_synced_at,
            lag_bound_s=src.lag_bound_s,
        )
        for namespace in asked
        for src in found[namespace]
        if src.shown_to_all or (namespace, src.source_id) in searched
    ]
    listed.sort(key=lambda s: (s.state == "current", s.name))
    return listed


async def live_sources(org: str, namespaces: Sequence[str]) -> dict[tuple[str, str], str]:
    """`{(namespace, name): source id}` of the active sources of `namespaces`, from the
    read `coverage_sources` makes and keeps. Raises what that read raised:
    `SourcesOverBound` past `SOURCE_READ_ROWS` sources."""
    asked = _asked(namespaces)
    found = await _judged(org, asked)
    return {(ns, src.name): src.source_id for ns in asked for src in found[ns]}


def _asked(namespaces: Sequence[str]) -> list[str]:
    """`namespaces` once each, the mirrors and code stores aside: none holds a source."""
    return [ns for ns in dict.fromkeys(namespaces) if not is_reserved_name(ns)]


async def _judged(org: str, namespaces: list[str]) -> _Read:
    """The judged sources of `namespaces`: kept, in flight, or read now under the
    request's tag."""
    request_id = request_id_var.get()
    tag = f"{_TAG} {request_id}" if request_id else _TAG
    return await _reads.get(org, namespaces, lambda org, missed: _shared_read(org, missed, tag))


def _unread(error: BaseException) -> SourcesUnread:
    """`error` as `SourcesUnread`, noted `coverage_sources_unread`. The read that failed
    logs its error once (`_shared_read`), however many searches waited for it; a search
    that stopped waiting is no failure to log."""
    degradations.partial("knowledge", "coverage_sources_unread", error)
    return SourcesUnread(error)


async def _shared_read(org: str, namespaces: list[str], tag: str) -> _Read:
    """`_read` under `tag`, charged to the org, its failure logged: once a read, whether
    a search waited for it or not. A set of namespaces kept over the bound is not read
    again, and logs nothing more."""
    if _over_bound.get((org, frozenset(namespaces))):
        raise SourcesOverBound()
    set_query_tag(tag)
    set_quota_key(org_quota_key(org))
    try:
        return await _read(org, namespaces)
    except Exception as e:
        log.warning("coverage sources unread for org %s: %s", log_value(org), error_summary(e))
        raise


async def _read(org: str, namespaces: list[str]) -> _Read:
    """Read the active sources of `namespaces` and their states, and judge each source:
    two statements for the names one parameter carries. Raises `SourcesOverBound` past
    `SOURCE_READ_ROWS` sources, and keeps that for the set read."""
    began = time.monotonic()
    sources = await store.coverage_sources_in(org, namespaces, limit=SOURCE_READ_ROWS + 1)
    if len(sources) > SOURCE_READ_ROWS:
        _over_bound.put((org, frozenset(namespaces)), True, started=began)
        raise SourcesOverBound()
    states = (
        await store.read_states_of(
            org, {(src.namespace, src.name): src.source_id for src in sources}
        )
        if sources
        else {}
    )
    # No budget pause: a search never reads the budget store.
    healths = health_rows(sources, states, {}, utc_now())
    judged: dict[str, list[_Listed]] = {ns: [] for ns in namespaces}
    for src in sources:
        health = healths[src.source_id]
        judged[src.namespace].append(
            _Listed(
                source_id=src.source_id,
                shown_to_all=src.access == NAMESPACE_ACCESS,
                name=src.name,
                kind=src.kind,
                state=health.state,
                last_synced_at=health.last_synced_at,
                lag_bound_s=health.lag_bound_s,
            )
        )
    return {namespace: tuple(listed) for namespace, listed in judged.items()}
