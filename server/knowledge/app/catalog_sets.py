"""A namespace's document sets as the catalogue lists them (docs/features/knowledge.md,
Catalogue): the repository document sets written into it and the sets pushed to it, its
largest tags over the documents no source or repository wrote. Each is counted over the
documents every reader of the namespace may read, with no access list and no user, so a
set never counts a restricted or a person's document.

A read never counts. `refresh` counts a namespace's sets in the background, at most once
every SETS_FRESH_S per namespace across replicas (a lease it leaves to expire), and keeps
them in `loom.knowledge_source_stats` as rows of no source: one `sets` row per refresh
naming the generation of `pushed` and `repo_set` rows that stands and whether the count
failed, those rows rewritten only when they changed or daily, as a source's are
(`catalog_stats`). `read` answers the newest generation at once: a namespace with none,
or one older than SETS_FRESH_S, starts a refresh and the read does not wait for it, so
the catalogue keeps its latency. A later page of a catalogue reads the generation its
first page read and serves of it only the sets the newest generation still holds. A
replica starts one refresh of a namespace every SETS_FRESH_S at most, whatever the reads
between, and the lease spaces them across replicas. A replica counts SETS_AT_ONCE
namespaces at a time, so a read that reaches many stale namespaces does not scan them all
at once: a refresh that finds every slot taken reads nothing and leaves its namespace to
the next read, so no refresh waits behind another's count.
"""

from __future__ import annotations

import json
import re
import weakref
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from server.code.domain.index.repo_documents import ADDRESS_ROOT
from server.core import leases
from server.core.background import create_deferred_task
from server.core.ch import set_query_tag, statement_timeout
from server.core.datetimes import as_aware_utc, parse_iso_aware, to_whole_ms, utc_now
from server.core.slots import LoopSemaphores, loop_semaphore
from server.knowledge.app import catalog_stats
from server.knowledge.app.catalog_stats import Generation, GenerationOf
from server.knowledge.domain.catalog_card import RESERVED_PREFIX_START, RESERVED_PREFIXES
from server.knowledge.domain.sources import (
    REPO_DOCUMENTS_ACTOR,
    SOURCE_METADATA_OWNERS,
    json_object,
)
from server.knowledge.store import catalog as catalog_store
from server.knowledge.store.catalog import SETS_SOURCE, Clocked, ShownStat, StatRow, stat_row
from server.observability import degradations
from server.workers.holds import Held

OP = "knowledge.catalog"
# A namespace's sets are counted as often as a source's rows: the governance cadence.
SETS_FRESH_S = catalog_stats.REFRESH_AFTER_S
SETS_TIMEOUT_S = 30  # not a setting: one count statement's bound
PUSHED_TOP = 20  # not a setting: the pushed sets one namespace lists
REPO_SETS_MAX = 1000  # not a setting: the repository sets one namespace lists
SETS_AT_ONCE = 2  # not a setting: the counts one replica runs at once, each a FINAL scan
# The kinds of a namespace's set rows, each generation holding both.
SET_KINDS: tuple[catalog_store.StatKind, ...] = ("pushed", "repo_set")
# A tag Loom writes on a copy itself, or a page property's facet: no pushed set.
RESERVED_RE = "^(" + "|".join(map(re.escape, (*RESERVED_PREFIXES, RESERVED_PREFIX_START))) + ")"
# The writers whose documents are a source's or a repository's, never a pushed set.
SOURCE_ACTORS = tuple(SOURCE_METADATA_OWNERS)
# {(org, namespace)} of the refreshes this replica started, each held SETS_FRESH_S unless
# it found no free slot: the reads between start none, so the lease is taken once a
# window, not once a read.
_STARTED: Held[tuple[str, str]] = Held()
# The count slots of each event loop, SETS_AT_ONCE each.
_SLOTS: LoopSemaphores = weakref.WeakKeyDictionary()


@dataclass(frozen=True, slots=True)
class SetsRead:
    """The document sets of the namespaces a catalogue read."""

    # {namespace: its `pushed` and `repo_set` rows}, of the generation that stands.
    rows: dict[str, list[ShownStat]] = field(default_factory=dict)
    # The newest `sets` row now, which a later page checks its cursor's time against;
    # None for none.
    newest: datetime | None = None
    # Namespaces with no generation standing: never counted, or last counted more than
    # STANDS_MAX_S ago. An unpinned read starts their refresh, and a later read lists them.
    pending: tuple[str, ...] = ()
    # Namespaces whose sets could not be read, or whose count failed with no generation
    # standing.
    unread: tuple[str, ...] = ()


def _marker(body: str) -> tuple[Generation | None, bool]:
    """The generation a `sets` row names as standing, None for none, and whether the
    count that wrote it failed."""
    held = json_object(body)
    failed, raw = held.get("failed") is True, held.get("sets")
    if not isinstance(raw, dict) or (at := parse_iso_aware(raw.get("at"))) is None:
        return None, failed
    return Generation(at, str(raw.get("digest") or "")), failed


def _set_row(
    org: str, namespace: str, kind: catalog_store.StatKind, at: datetime, **columns: Any
) -> StatRow:
    """A row of the namespace's sets: of no source, kept in the namespace itself."""
    return stat_row(
        org,
        namespace,
        SETS_SOURCE,
        home_namespace=namespace,
        source_name="",
        kind=kind,
        computed_at=at,
        **columns,
    )


def _marker_row(
    org: str, namespace: str, standing: Generation | None, at: datetime, *, failed: bool = False
) -> StatRow:
    body: dict[str, Any] = {}
    if standing is not None:
        body["sets"] = {"at": standing.at.isoformat(), "digest": standing.digest}
    if failed:
        body["failed"] = True
    return _set_row(org, namespace, "sets", at, body=json.dumps(body))


def _start(org: str, namespace: str) -> None:
    """Start a refresh of the namespace unless this replica started one within
    SETS_FRESH_S."""
    key = (org, namespace)
    if _STARTED.left(key) > 0:
        return
    _STARTED.hold([key], SETS_FRESH_S)
    create_deferred_task(refresh(org, namespace), name="catalog-sets")


def _standing(marker: Clocked | None, now: datetime) -> tuple[Generation | None, bool]:
    """The generation a namespace's `sets` row names that stands at `now`, None for none,
    and whether the count that wrote the row failed."""
    if marker is None:
        return None, False
    held, failed = _marker(marker[1])
    return catalog_stats.stands(held, now), failed


def _generations(namespace: str, standing: Generation | None) -> dict[GenerationOf, datetime]:
    if standing is None:
        return {}
    return {(namespace, SETS_SOURCE, kind): standing.at for kind in SET_KINDS}


async def read(org: str, namespaces: Sequence[str], *, at_or_before: datetime | None) -> SetsRead:
    """The sets of `namespaces` that stand: the newest generation, or for a later page the
    one the newest `sets` row written `at_or_before` names, of whose rows it keeps those
    the newest generation still holds (`catalog_stats.read_held`), so a tag no document
    carries now is served by no page. An unpinned read starts a refresh of each namespace
    with no generation or one older than SETS_FRESH_S, and never waits for it."""
    if not namespaces:
        return SetsRead()

    async def markers_at(at: datetime | None) -> dict[str, Clocked]:
        return await catalog_store.newest_sets(org, namespaces, at_or_before=at)

    try:
        latest, markers = await catalog_stats.latest_and_pinned(markers_at, at_or_before)
    except Exception as e:  # noqa: BLE001 — the sets must not fail the cards
        degradations.partial(OP, "sets_unread", e)
        return SetsRead(unread=tuple(namespaces))
    now = utc_now()
    written_at = {ns: as_aware_utc(at) for ns, (at, _) in latest.items()}
    read_gens: dict[GenerationOf, datetime] = {}
    current: dict[GenerationOf, datetime] = {}
    pending: list[str] = []
    unread: list[str] = []
    for ns in namespaces:
        standing, failed = _standing(markers.get(ns), now)
        if standing is None:
            (unread if failed else pending).append(ns)
        read_gens |= _generations(ns, standing)
        current |= _generations(ns, _standing(latest.get(ns), now)[0])
        written = written_at.get(ns)
        if at_or_before is None and (
            written is None or now - written >= timedelta(seconds=SETS_FRESH_S)
        ):
            _start(org, ns)
    try:
        held = await catalog_stats.read_held(org, read_gens, current)
    except Exception as e:  # noqa: BLE001 — the sets must not fail the cards
        degradations.partial(OP, "sets_unread", e)
        counted = tuple(ns for ns in namespaces if ns not in pending)
        return SetsRead(pending=tuple(pending), unread=counted)
    out: dict[str, list[ShownStat]] = {}
    for r in held.rows:
        out.setdefault(r["namespace"], []).append(r)
    newest = max(written_at.values(), default=None)
    return SetsRead(out, newest, tuple(pending), tuple(unread))


def _rows(
    org: str,
    namespace: str,
    kind: catalog_store.StatKind,
    found: Sequence[Mapping[str, Any]],
    at: datetime,
) -> list[StatRow]:
    return [
        _set_row(
            org,
            namespace,
            kind,
            at,
            item_key=str(r["tag"]),
            documents=int(r["documents"]),
            newest_at=r["newest_at"],
        )
        for r in found
    ]


async def refresh(org: str, namespace: str) -> None:
    """Count the namespace's sets and keep them, in one of this replica's SETS_AT_ONCE
    count slots, once every replica runs the stats table's migration and no replica took
    the namespace's lease within SETS_FRESH_S. A refresh never waits for a slot: one that
    finds them all taken reads nothing, not even the replicas' heartbeats, and ends its
    namespace's hold, so the next read starts it again, and refreshes started faster
    than counts end do not pile up. The slot is taken before the fleet check and the
    lease, so a refresh that does not count holds no lease. A failed count writes a
    `sets` row that says it failed, naming the generation that stands (none when even
    that read failed), so a namespace never counted reads as unread, not pending; the
    next count waits for the lease to expire."""
    set_query_tag("catalog.sets.refresh")
    try:
        slots = loop_semaphore(_SLOTS, SETS_AT_ONCE)
        if slots.locked():
            _STARTED.release([(org, namespace)])
            return
        async with slots:  # free: taken with no wait
            if not await catalog_stats.require_stats_fleet():
                return
            # Never released: its TTL spaces one namespace's refreshes SETS_FRESH_S apart.
            if await leases.take(f"catalog-sets:{org}:{namespace}", ttl_s=SETS_FRESH_S) is None:
                return
            await _count(org, namespace)
    except Exception as e:  # noqa: BLE001 — a failed refresh keeps the previous generation served
        degradations.partial(OP, "sets_unread", e)


async def _count(org: str, namespace: str) -> None:
    """Count the namespace's sets and keep them. The rows are stamped once the counts are
    read, just before they are written: a row stamped when the count began could land
    after a catalogue's first page read the stats yet sort at or before that page's time,
    and so join the chain's later pages, which read the rows stamped by then."""
    standing: Generation | None = None
    try:
        before = (await catalog_store.newest_sets(org, [namespace])).get(namespace)
        standing = _marker(before[1])[0] if before else None
        with statement_timeout(SETS_TIMEOUT_S):
            pushed = await catalog_store.pushed_sets(
                org, namespace, reserved=RESERVED_RE, actors=SOURCE_ACTORS, top=PUSHED_TOP
            )
            repos = await catalog_store.repo_sets(
                org, namespace, root=ADDRESS_ROOT, actor=REPO_DOCUMENTS_ACTOR, limit=REPO_SETS_MAX
            )
    except Exception:
        # Kept so a read tells a count that failed from one not run yet; `refresh` notes it.
        failed = _marker_row(org, namespace, standing, to_whole_ms(utc_now()), failed=True)
        await catalog_store.write_stats([failed])
        raise
    now = to_whole_ms(utc_now())  # the column's precision
    rows = [
        *_rows(org, namespace, "pushed", pushed, now),
        *_rows(org, namespace, "repo_set", repos, now),
    ]
    digest = catalog_stats.digest(rows)
    out: list[StatRow] = []
    if standing is None or catalog_stats.rewrite_due(standing, digest, now):
        out += rows
        standing = Generation(now, digest)
    out.append(_marker_row(org, namespace, standing, now))
    await catalog_store.write_stats(out)
