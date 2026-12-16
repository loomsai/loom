"""Which copies of sources assigned to a worker subject a read leaves out: those of a
source whose connection nobody verified within the bound.

The only evidence that an assigned source's connection still stands is its worker's
last turn that ended without an error (`schedule.verified_stamp`). A source whose stamp
is older than `bound_seconds()` is withheld: a statement that reads documents or chunks
leaves out every address under its prefix (`Withheld.sql`). Nothing is written or
deleted, so the copies are served again by the first request after a turn ends without
an error.

A process keeps each namespace's stamps for `STAMP_CACHE_SECONDS` and compares them
with the bound on every request, so a changed bound applies at once and a namespace
with no assigned source costs no statement. The stored stamp only moves forward, so a
kept stamp is never newer than the stored one: the cache can withhold that long after a
verification on another replica and never serves past the bound. The cache is this
process's alone and can be lost: a miss reads the store.

Fail closed: stamps that cannot be read withhold every copy address of the namespaces
asked, for that request, and nothing is kept.
"""

from __future__ import annotations

import asyncio
import contextvars
import logging
import time
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, NamedTuple

from server.core import ch_params
from server.core.ch import set_query_tag
from server.core.datetimes import as_aware_utc, utc_now
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.naming import is_reserved_name
from server.core.ttl_cache import TtlCache
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain.assigned_source import copy_source_id, is_copy_address, withheld_sql
from server.knowledge.domain.sources import json_object
from server.knowledge.store import sources as store
from server.observability import degradations
from server.settings import settings

log = logging.getLogger(__name__)

# How long a process answers from the stamps it read: what a verified source waits on a
# replica that did not take its worker's commit.
STAMP_CACHE_SECONDS = 30.0  # not a setting: bounds how stale a kept stamp is
# Assigned sources one read returns; a read that finds more is a failed read.
STAMP_READ_ROWS = 10_000  # not a setting: a bound on one statement


class SourceStamp(NamedTuple):
    """An active assigned source and when its connection was last verified."""

    source_id: str
    stamp: datetime


class StampsUnread(RuntimeError):
    """A namespace's stamps were not read: one read found more assigned sources than
    it may return, or a reader that cannot answer without them found them unread."""


def bound_seconds() -> int:
    """Seconds past its stamp at which a source's copies stop being served: the smaller
    of the withhold bound and the copy age bound, read on every call."""
    return min(
        int(settings.knowledge_source_worker_copy_withhold_seconds),
        int(settings.knowledge_source_worker_copy_max_age_seconds),
    )


@dataclass(frozen=True)
class CopyTimes:
    """When a source's copies stop being served and when they are deleted, each unless
    its worker verifies the connection first."""

    withheld_at: datetime
    delete_at: datetime

    def withheld(self, now: datetime) -> bool:
        """Whether the copies are withheld at `now` with their deletion still ahead:
        past `withheld_at`, as a read leaves them out, and at most at `delete_at`."""
        return self.withheld_at < now <= self.delete_at


def times(stamp: datetime) -> CopyTimes:
    """The two times of a source whose connection was last verified at `stamp`
    (`schedule.verified_stamp`): the stamp plus `bound_seconds()`, and the stamp plus
    the copy age bound. Both settings are read on every call. A withhold bound at or
    above the copy age bound gives two equal times, which no moment lies between."""
    return CopyTimes(
        withheld_at=stamp + timedelta(seconds=bound_seconds()),
        delete_at=stamp
        + timedelta(seconds=int(settings.knowledge_source_worker_copy_max_age_seconds)),
    )


_Stamps = dict[str, tuple[SourceStamp, ...]]
# Each namespace's stamps, kept STAMP_CACHE_SECONDS from the start of their read.
_cache: TtlCache[tuple[str, str], tuple[SourceStamp, ...]] = TtlCache(
    STAMP_CACHE_SECONDS, name="knowledge.copy_stamps", maxsize=10_000
)
# The read under way for each namespace that missed: a second request waits for it.
_reading: dict[tuple[str, str], asyncio.Task[_Stamps]] = {}


def forget(org: str, namespace: str) -> None:
    """Drop the namespace's stamps, and keep nothing of a read of them under way: the
    next request reads the store."""
    _cache.pop((org, namespace), None)
    _reading.pop((org, namespace), None)


def reset() -> None:
    """Tests only."""
    _cache.clear()
    _reading.clear()


async def _read(org: str, namespaces: list[str], ch: Any) -> _Stamps:
    rows = await store.assigned_in(org, namespaces, limit=STAMP_READ_ROWS + 1, ch=ch)
    if len(rows) > STAMP_READ_ROWS:
        raise StampsUnread("assigned sources over the read's bound")
    states = (
        await store.read_states_of(
            org, {(row.namespace, row.name): row.source_id for row in rows}, ch=ch
        )
        if rows
        else {}
    )
    found: dict[str, list[SourceStamp]] = {namespace: [] for namespace in namespaces}
    for row in rows:
        detail = json_object(states.get((row.namespace, row.name), {}).get("detail", ""))
        stamp = schedule.verified_stamp(schedule.turn_state(detail), created_at=row.created_at)
        found[row.namespace].append(SourceStamp(row.source_id, stamp))
    return {namespace: tuple(stamps) for namespace, stamps in found.items()}


async def _read_and_keep(org: str, namespaces: list[str], ch: Any) -> _Stamps:
    """Read the stamps of `namespaces` together and keep each namespace's, unless it
    was forgotten meanwhile: a commit that landed during the read may be missing from it."""
    set_query_tag("knowledge.copy_stamps")
    mine = asyncio.current_task()
    began = time.monotonic()
    try:
        found = await _read(org, namespaces, ch)
        for namespace in namespaces:
            if _reading.get((org, namespace)) is mine:
                _cache.put((org, namespace), found[namespace], started=began)
        return found
    finally:
        for namespace in namespaces:
            if _reading.get((org, namespace)) is mine:
                del _reading[(org, namespace)]


def _seen(read: asyncio.Task[_Stamps]) -> None:
    # A read every waiter left still ends: its error is read here, so none is unhandled.
    if not read.cancelled():
        read.exception()


async def stamps(org: str, namespaces: Sequence[str], *, ch: Any = None) -> _Stamps:
    """For each namespace, its active assigned sources and their stamps. A reserved name
    is answered `()` with no read: the gate admits no token to it and no source is
    assigned there. The others are answered from this process's cache; the namespaces
    that miss are read together, and requests that miss one namespace at the same
    moment share one read. A read that fails, or finds more than `STAMP_READ_ROWS`
    sources, raises and keeps nothing."""
    out: _Stamps = {}
    waits: dict[str, asyncio.Task[_Stamps]] = {}
    missed: list[str] = []
    for namespace in dict.fromkeys(namespaces):
        if is_reserved_name(namespace):
            out[namespace] = ()
            continue
        kept = _cache.get((org, namespace))
        if kept is not None:
            out[namespace] = kept
            continue
        under_way = _reading.get((org, namespace))
        if under_way is not None:
            waits[namespace] = under_way
        else:
            missed.append(namespace)
    if missed:
        # A context of its own: the read answers every request that waits for it, so
        # no one request's quota key, query tag or deadline is the read's.
        read = asyncio.get_running_loop().create_task(
            _read_and_keep(org, sorted(missed), ch), context=contextvars.Context()
        )
        read.add_done_callback(_seen)
        for namespace in missed:
            _reading[(org, namespace)] = waits[namespace] = read
    for namespace, read in waits.items():
        # Shielded: a request that is cancelled leaves the read to the others waiting.
        out[namespace] = (await asyncio.shield(read))[namespace]
    return out


@dataclass(frozen=True)
class Withheld:
    """What one request leaves out of the documents and chunks it reads."""

    # (namespace, source id) of each source past the bound.
    pairs: frozenset[tuple[str, str]] = frozenset()
    # The namespaces whose stamps could not be read: every copy address there is left out.
    unread: frozenset[str] = frozenset()

    def hides(self, namespace: str, source_uri: str) -> bool:
        """Whether the address is left out: a copy address of an unread namespace, or
        one under the prefix of a source past the bound in that namespace."""
        if not is_copy_address(source_uri):
            return False
        return namespace in self.unread or (namespace, copy_source_id(source_uri)) in self.pairs

    def sql(self, params: dict[str, Any]) -> str:
        """`hides` as a WHERE term over `namespace` and `source_uri`, its values set in
        `params`; '' when nothing is left out (`withheld_sql`). The pairs are bound in
        parameters that each fit one form field of a ClickHouse request."""
        return withheld_sql(self.pairs, self.unread, params, fields=ch_params.chunks)


async def withheld(org: str, namespaces: Sequence[str], *, ch: Any = None) -> Withheld:
    """The sources of `namespaces` whose stamp is more than `bound_seconds()` old; a
    stamp exactly at the bound is served. The comparison is made on every call against
    the kept stamps. Never raises: stamps that cannot be read leave out every copy
    address of the namespaces asked, and the request is noted `copy_stamps_unread`."""
    try:
        found = await stamps(org, namespaces, ch=ch)
    except Exception as e:  # noqa: BLE001 — an unread freshness withholds, it must not fail the read
        log.warning(
            "copy stamps unread for org %s; its copy addresses are withheld: %s",
            log_value(org),
            error_summary(e),
        )
        degradations.partial("knowledge", "copy_stamps_unread")
        return Withheld(unread=frozenset(ns for ns in namespaces if not is_reserved_name(ns)))
    bound = bound_seconds()
    now = utc_now()
    return Withheld(
        pairs=frozenset(
            (namespace, source.source_id)
            for namespace, sources in found.items()
            for source in sources
            if (now - source.stamp).total_seconds() > bound
        )
    )


async def waiting_counts(
    org: str, namespace: str, now: datetime, *, ch: Any = None
) -> dict[str, int]:
    """What the namespace's weekly reminder counts of its assigned sources:
    `sources_withheld`, how many have their copies withheld at `now` with the deletion
    still ahead (`CopyTimes.withheld`, the source list's count), and `sources_delete_at`,
    the earliest of their deletion times in whole epoch seconds. `{}` when none is
    withheld. A naive `now` is read as UTC. The stamps are those `stamps` answers, and
    what it raises is raised: stamps that cannot be read are no zero. It takes no
    principal: its caller is the reminder pass, past that pass's gates."""
    sources = (await stamps(org, [namespace], ch=ch))[namespace]
    at = as_aware_utc(now)
    due = [
        when.delete_at for when in (times(source.stamp) for source in sources) if when.withheld(at)
    ]
    if not due:
        return {}
    return {"sources_withheld": len(due), "sources_delete_at": int(min(due).timestamp())}


async def hidden(org: str, namespace: str, source_uri: str, *, ch: Any = None) -> bool:
    """Whether a read of the one document at `source_uri` leaves it out. An address
    that is no copy address is never left out, and costs no read."""
    if not is_copy_address(source_uri):
        return False
    return (await withheld(org, [namespace], ch=ch)).hides(namespace, source_uri)


async def served(
    org: str, namespace: str, source_uris: Iterable[str], *, ch: Any = None
) -> list[str]:
    """`source_uris` in order, without the addresses a read of the namespace leaves
    out: a read that takes its addresses from here answers those as addresses that
    hold nothing. The sources past the bound are read once for the list, and not at
    all when no address is a copy address."""
    uris = list(source_uris)
    if not any(is_copy_address(uri) for uri in uris):
        return uris
    held = await withheld(org, [namespace], ch=ch)
    return [uri for uri in uris if not held.hides(namespace, uri)]
