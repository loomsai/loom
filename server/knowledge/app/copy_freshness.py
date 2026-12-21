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

A process that changes a namespace's sources or stamps drops the stamps it keeps of the
namespace (`forget`) and reads them next with sequential consistency, so the change
applies there at once, and on every other process within `STAMP_CACHE_SECONDS`.

A source switched to `access: mirrored` keeps its copies in the namespace's mirror, each
judged by its own list, and has no stamp. The copies it left in the namespace are read as
past every bound (`SWITCHED_STAMP`) while the retirement its switch queued there waits,
whatever the source's row says since (removed, or its name taken by a newer source), so
no reader of the namespace is served one after the switch.

Fail closed: stamps that cannot be read withhold every copy address of the namespaces
asked, for that request, and nothing is kept.

An answer that reports coverage counts the copies its ranked statements withheld
(`counted_rows`): the statement selects the withheld term's positive form as a column in
place of filtering on it, reads twice its rows, serves the first rows that are not held
and counts the copies of the held rows ranked ahead of the last row served, so the count
stays inside the statement's own candidate head. A request that counts nothing sends the
statement unchanged.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from server.core import ch_params
from server.core.ch import sequential_reads, set_query_tag
from server.core.datetimes import as_aware_utc, utc_now
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.naming import is_reserved_name
from server.core.read_envelope import WithheldReason
from server.core.ttl_cache import TtlCache
from server.knowledge.app import coverage_tally
from server.knowledge.app.namespace_reads import NamespaceReads
from server.knowledge.domain import source_worker_schedule as schedule
from server.knowledge.domain.assigned_source import (
    copy_source_id,
    held_sql,
    is_copy_address,
    withheld_sql,
)
from server.knowledge.domain.sources import json_object
from server.knowledge.store import source_retirements as retirements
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
    """An active assigned source and when its connection was last verified, or a source
    whose copies a switch left in the namespace, with `SWITCHED_STAMP`."""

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


# The stamp of a source's copies a switch to `access: mirrored` left in the namespace: past
# every bound, so they are withheld and counted as due for deletion, never as coming back.
SWITCHED_STAMP = datetime.min.replace(tzinfo=UTC)

_Stamps = dict[str, tuple[SourceStamp, ...]]
# Each namespace's stamps, kept STAMP_CACHE_SECONDS from the start of their read.
_cache: TtlCache[tuple[str, str], tuple[SourceStamp, ...]] = TtlCache(
    STAMP_CACHE_SECONDS, name="knowledge.copy_stamps", maxsize=10_000
)
_reads = NamespaceReads(_cache, name="knowledge.copy_stamps")
# The namespaces this process changed since their last read (`forget`), read next with
# sequential consistency, for STAMP_CACHE_SECONDS: by then every other process reads the
# change too, so a namespace nobody reads here holds no entry past it.
_changed: TtlCache[tuple[str, str], bool] = TtlCache(
    STAMP_CACHE_SECONDS, name="knowledge.copy_stamps_changed", maxsize=10_000
)


def forget(org: str, namespace: str) -> None:
    """Drop the namespace's stamps, and keep nothing of a read of them under way: the
    next request reads the store, with sequential consistency, so it finds the change
    this process just made though this replica has not received it yet."""
    _changed.put((org, namespace), True)
    _reads.forget(org, namespace)


def reset() -> None:
    """Tests only."""
    _reads.clear()
    _changed.clear()


async def _read(org: str, namespaces: list[str], ch: Any) -> _Stamps:
    """The stamps of `namespaces`, read with sequential consistency when this process
    changed one of them since its last read (`forget`). A namespace changed while the read
    runs, or whose read fails, is read so again by the next read."""
    set_query_tag("knowledge.copy_stamps")
    changed = [key for namespace in namespaces if _changed.pop(key := (org, namespace))]
    try:
        with sequential_reads() if changed else contextlib.nullcontext():
            return await _read_stamps(org, namespaces, ch)
    except BaseException:
        for key in changed:
            _changed.put(key, True)
        raise


async def _read_stamps(org: str, namespaces: list[str], ch: Any) -> _Stamps:
    # The switches are read whatever the source's row says now: one removed since its
    # switch, or whose name a newer source took, leaves its copies withheld until they
    # are retired.
    rows, moved = await asyncio.gather(
        store.assigned_in(org, namespaces, limit=STAMP_READ_ROWS + 1, ch=ch),
        retirements.switched_in(org, namespaces, limit=STAMP_READ_ROWS + 1, ch=ch),
    )
    if len(rows) > STAMP_READ_ROWS or len(moved) > STAMP_READ_ROWS:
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
    for namespace, source_id in sorted(moved):
        found[namespace].append(SourceStamp(source_id, SWITCHED_STAMP))
    return {namespace: tuple(stamps) for namespace, stamps in found.items()}


async def stamps(org: str, namespaces: Sequence[str], *, ch: Any = None) -> _Stamps:
    """For each namespace, its active assigned sources and their stamps, and the sources
    whose copies a switch left there (`SWITCHED_STAMP`). A reserved name is answered `()`
    with no read: the gate admits no token to it and no source is assigned there. The
    others are answered from this process's cache; the namespaces
    that miss are read together, and requests that miss one namespace at the same
    moment share one read (`NamespaceReads`). A read that fails, or finds more than
    `STAMP_READ_ROWS` sources, raises and keeps nothing."""
    asked = list(dict.fromkeys(namespaces))
    found = await _reads.get(
        org,
        [namespace for namespace in asked if not is_reserved_name(namespace)],
        lambda org, missed: _read(org, sorted(missed), ch),
    )
    return {namespace: found.get(namespace, ()) for namespace in asked}


@dataclass(frozen=True)
class Withheld:
    """What one request leaves out of the documents and chunks it reads."""

    # (namespace, source id) of each source past the bound.
    pairs: frozenset[tuple[str, str]] = frozenset()
    # The namespaces whose stamps could not be read: every copy address there is left out.
    unread: frozenset[str] = frozenset()
    # Of `pairs`, those past the copy age bound as well: their copies are due for deletion.
    stale: frozenset[tuple[str, str]] = frozenset()

    def __bool__(self) -> bool:
        """Whether anything is left out."""
        return bool(self.pairs or self.unread)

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

    def held_sql(self, params: dict[str, Any]) -> tuple[str, str]:
        """The two expressions a counted statement selects as `held` and `stale`: a row
        `sql` leaves out, and of those a copy past the copy age bound. Bound in `params`
        under the names `sql` binds, so one statement may carry both."""
        return held_sql(self.pairs, self.stale, self.unread, params, fields=ch_params.chunks)


@dataclass(frozen=True)
class Served:
    """The rows a counted statement serves and the held rows ranked ahead of the last of
    them, the copies it withheld."""

    rows: list[dict[str, Any]]
    held: list[dict[str, Any]]
    # Fewer rows than asked for were served while the statement returned all it read:
    # rows the held ones crowded out may follow, so the statement is read again.
    short: bool


def served_and_held(rows: Sequence[dict[str, Any]], window: int) -> Served:
    """Of the rows of a counted statement, which reads twice `window` with the columns
    `held` and `stale` (`Withheld.held_sql`): the first `window` rows that are not held,
    in order, and the held rows ranked before the last of them."""
    served: list[dict[str, Any]] = []
    held: list[dict[str, Any]] = []
    for row in rows:
        if len(served) == window:
            break
        (held if row["held"] else served).append(row)
    return Served(served, held, short=len(served) < window and len(rows) >= 2 * window)


def count_held(rows: Iterable[dict[str, Any]]) -> None:
    """Count the copies of the held `rows` of a counted statement into the open tally,
    each address once: a copy past the copy age bound under `stale_copy`, any other
    under `unverified_copy`."""
    for row in rows:
        reason: WithheldReason = "stale_copy" if row["stale"] else "unverified_copy"
        coverage_tally.add_withheld(reason, [(row["namespace"], row["source_uri"])])


# A ranked statement as `counted_read` sends it: as it is (None), or counting the copies
# it withholds, selecting the two expressions of `Withheld.held_sql`.
Read = Callable[[tuple[str, str] | None], Awaitable[list[dict[str, Any]]]]


async def counted_read(
    held: Withheld, params: dict[str, Any], window: int, read: Read
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """The rows one ranked statement that reads `window` rows serves, and the held rows
    ranked ahead of the last of them, whose copies the caller counts (`count_held`).
    `read(None)` sends the statement as it is, its WHERE leaving the withheld copies
    out; `read(terms)` sends it without that term, selecting `terms`
    (`Withheld.held_sql`, bound in `params`) as `held` and `stale` and reading twice the
    rows. With nothing withheld, or no tally open, only `read(None)` runs and no row is
    held. The rows served are those `read(None)` returns whenever the held rows leave
    `window` others in the counted read; otherwise `read(None)` runs as well and its
    rows are served, beside the first read's held rows."""
    if not held or not coverage_tally.counting():
        return await read(None), []
    served = served_and_held(await read(held.held_sql(params)), window)
    return (await read(None) if served.short else served.rows), served.held


async def counted_rows(
    held: Withheld, params: dict[str, Any], window: int, read: Read
) -> list[dict[str, Any]]:
    """The rows `counted_read` serves, the copies of its held rows counted into the open
    tally: every copy ranked ahead of the last row served."""
    rows, held_rows = await counted_read(held, params, window, read)
    count_held(held_rows)
    return rows


async def withheld(org: str, namespaces: Sequence[str], *, ch: Any = None) -> Withheld:
    """The sources of `namespaces` whose stamp is more than `bound_seconds()` old, and of
    those the ones past the copy age bound (`Withheld.stale`); a stamp exactly at the
    bound is served. The comparison is made on every call against the kept stamps.
    Never raises: stamps that cannot be read leave out every copy address of the
    namespaces asked, and the request is noted `copy_stamps_unread`."""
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
    max_age = int(settings.knowledge_source_worker_copy_max_age_seconds)
    now = utc_now()
    past = {
        (namespace, source.source_id): age
        for namespace, sources in found.items()
        for source in sources
        if (age := (now - source.stamp).total_seconds()) > bound
    }
    return Withheld(
        pairs=frozenset(past),
        stale=frozenset(pair for pair, age in past.items() if age > max_age),
    )


async def withheld_at(
    org: str, pairs: Iterable[tuple[str, str]], *, refuse_unread: bool = False, ch: Any = None
) -> Withheld:
    """`withheld` for the namespaces that store a copy address among `pairs`, each the
    (namespace, address) a read checks, in one call; `pairs` with no copy address read
    nothing. With `refuse_unread`, stamps that cannot be read raise `StampsUnread`: for a
    reader that would take an unread stamp for a missing document or an unverified
    source."""
    namespaces = sorted({namespace for namespace, uri in pairs if is_copy_address(uri)})
    if not namespaces:
        return Withheld()
    held = await withheld(org, namespaces, ch=ch)
    if refuse_unread and held.unread:
        raise StampsUnread("the namespace's copy stamps were not read")
    return held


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
