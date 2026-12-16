"""The relink pass: every fact a row holds by its key's link alone gets a row link, and
every row link names its row's sort key.

A value written before rows were linked to facts (`loom.entity_triple_rows`,
`loom.entity_edge_rows`) is tied to its facts by its memory key only, and the write path
judges what such a row holds from its text or its age (`graph_holders.unlinked_holders`,
`projections.pairs_held_by_key`). The pass turns each such judgement into a link, by
inserts only. A link written before links carried their row's sort key, or by a build
that writes none, names no row a read by key can find: the pass writes it again with
the key. A sweep visits the namespaces that hold a key link or a row link in order and
runs seven legs in each:

- every triple link whose newest copy has no key: the same link with its row's key,
  which replaces the stored one at the next merge. A link whose row is gone or is
  stored under another user is left, and counted in a log line;
- the same for every pair link; a 'high' row's link to a pair of entities the row does
  not name is left too;
- every triple a key names and no link of the key's row does, facet edges aside: a link
  at the row's current value when the row holds the triple now, at no value
  (`NO_VALUE`) otherwise;
- the same for every pair of entities;
- every triple a live row links only at a value it no longer holds and still holds: a
  link at its current value (`live_holders`' carried links, and the key's link for a
  row linked at no value that came back to life);
- every triple a row retired behind another held and the live end of its chain keeps:
  that row's link, as the follow of a retirement writes it (`triple_follow.kept_links`);
- every pair a live row links only at a value it no longer holds, of two entities the
  row stores and its value still names: a link at its current value, as a revision
  that sends no entities keeps them (`set_entities.revision_entities`).

A first sweep reads every key link and every row. A later one reads, for the third and
fourth legs, the key links seen since the sweep before it began, and for the last three,
which read a row's text, the rows whose head was written since then. A row written since
under a key link seen before was written by a build that links its own facts, and holds
nothing by that link, so a later sweep that skips it misses only a link at `NO_VALUE`,
which changes no judgement. Every writer stamps a key link with the time it lands, a
replayed write too (`projections.write_entity_triples`). A sweep passes the namespaces
of an org that is not active, and reads every key link and row of an org whose registry
row changed since the sweep before began (`org_registry.changed_since`): an org made
active again holds writes from before its suspension that no window since holds. A
deleting or deleted org is never active again. A pass that finds the cell gate shut
stops where it is, so the sweep passes no active org.

A page reads its heads under FINAL in two steps: the sort keys of its rows, then the
heads of those keys, so the merge covers only their granules (`store.sql.heads_sql`).
Its own reads do, and so does the write path's judgement it calls on a page with
candidates (`two_step`). A write runs that judgement with one FINAL read
(`store.sql.final_sql`): two steps measured slower for its few rows in a small namespace,
the chain read included.

The judgement is the write path's, read where the write path reads it. A fact of a row
that was erased gets no link: the candidates are read from the rows as they are."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, replace
from datetime import datetime
from types import SimpleNamespace
from typing import Any

from server.core import org_registry, pg
from server.core.datetimes import naive_utc_now
from server.memory.app import (
    graph_holders,
    projections,
    set_entities,
    triple_follow,
    triple_projections,
)
from server.memory.domain import graph_relink as plan
from server.memory.domain import triples_follow_rows as tfr
from server.memory.domain.graph_relink import (
    CARRIED,
    DECLARED,
    KEPT,
    LEGS,
    PAIR_KEYS,
    PAIR_LINK_KEYS,
    TRIPLE_KEYS,
    TRIPLE_LINK_KEYS,
    Cursor,
)
from server.memory.store import graph_relink as store
from server.memory.store import pg_memory
from server.memory.store.rows import parse_memory_value
from server.workers import pass_context

# Key links, rows of their keys, or rows, one page reads.
PAGE = 1000  # not a setting: the page size of one read
# Stored row links one slice of a key leg reads; a page of `PAGE` is this many.
KEY_ROWS = 20000  # not a setting: the size of one read, and of the insert that keys it
# Namespaces one listing reads.
_NAMESPACES = 200  # not a setting: the page size of one read
# Pair links one insert carries, unless one row has more.
_INSERT = 5000  # not a setting: the size of one insert


@dataclass
class Progress:
    """What one pass did: where it stands, the facts it found with no link at their
    row's current value, each of which it linked, the links it gave their row's key
    (`keyed`) and those it left without one (`left`), whether it finished the namespace
    it was asked for (`relink_namespace`) and whether it finished a sweep (`relink`).
    `whole` holds the orgs whose every key link and row it reads."""

    cursor: Cursor
    found: int = 0
    keyed: int = 0
    left: int = 0
    finished: bool = False
    swept: bool = False
    whole: frozenset[str] = frozenset()


@dataclass
class _Budget:
    """When the pass stops starting pages: at `stop_after` (monotonic), or after
    `pages` pages."""

    stop_after: float | None = None
    pages: int | None = None

    def spent(self) -> bool:
        # A page boundary is also where a stopped pass stops writing.
        pass_context.check_stop()
        if self.pages is not None:
            self.pages -= 1
            return self.pages < 0
        return self.stop_after is not None and time.monotonic() >= self.stop_after


async def relink(
    ch: Any,
    cursor: Cursor,
    *,
    seconds: float | None = None,
    pages: int | None = None,
    page: int = PAGE,
) -> Progress:
    """Run the pass from `cursor` until the sweep ends, `seconds` have gone or `pages`
    pages were read. A sweep that ends leaves the cursor at the start of the next."""
    budget = _Budget(None if seconds is None else time.monotonic() + seconds, pages)
    progress = Progress(cursor)
    refused = await org_registry.work_refused()
    if refused is None:  # a shut cell gate: nothing may be taken
        return progress
    seq = org_registry.work_seq()
    if not cursor.began:
        cursor = replace(cursor, began=await _sweep_start(refused), orgs_began=seq)
    # A sweep's seq is the least its passes judged orgs by: a pass in another process
    # can judge by an older map.
    progress.cursor = replace(cursor, orgs_began=min(cursor.orgs_began, seq))
    progress.whole = await _changed_orgs(progress.cursor)
    while True:
        at = progress.cursor
        names = await store.namespaces_from(
            ch, org=at.org, namespace=at.namespace, limit=_NAMESPACES + 1
        )
        for org, namespace in names[:_NAMESPACES]:
            if (org, namespace) != (progress.cursor.org, progress.cursor.namespace):
                progress.cursor = _at_namespace(progress.cursor, org, namespace)
            if not org_registry.takes_work(org, refused):
                if org_registry.gate_shut():
                    return progress  # the gate shut mid-pass: the next pass starts here
                continue  # its org is not active on this cell: the sweep passes it
            pass_context.set_namespace(namespace)
            if not await _relink_namespace(ch, progress, budget, page):
                return progress
        at = progress.cursor
        if len(names) <= _NAMESPACES:
            # The next sweep reads what was written since this one began.
            progress.cursor = Cursor(
                at.sweeps + 1, since=at.began, keyed=at.keyed + 1, orgs_since=at.orgs_began
            )
            progress.swept = True
        else:
            progress.cursor = _at_namespace(at, *names[_NAMESPACES])
        pass_context.set_cursor(progress.cursor.text())
        if progress.swept:
            return progress


async def _sweep_start(refused: list[str]) -> str:
    """When a sweep starting now begins: now, or under Postgres the commit of the oldest
    memory row Postgres still owes ClickHouse when that is earlier, leaving out the orgs
    the sweep passes (`refused`). A row published after the sweep passed its namespace is
    then within the next sweep's window; one whose commit the read could not see yet was
    written just before the read, inside the window's clock margin."""
    began = naive_utc_now()
    if pg.enabled():
        owed = await pg_memory.oldest_owed_row_commit(refused)
        if owed is not None:
            began = min(began, owed)
    return began.replace(microsecond=0).isoformat()


# One leg's read of a page: the client, the place, the pass's count and the page size.
_Leg = Callable[[Any, Cursor, Progress, int], Awaitable["store.Page | store.Retired"]]


async def _changed_orgs(at: Cursor) -> frozenset[str]:
    """The orgs whose registry row changed since the sweep before `at`'s began. One that
    sweep passed and that is active again holds writes no later window holds."""
    since = at.written_since()
    if since is None:
        return frozenset()  # a first sweep reads every key link and row
    return frozenset(await org_registry.changed_since(at.orgs_since, since))


def _since(at: Cursor, progress: Progress) -> datetime | None:
    """Where a leg's read in `at`'s namespace starts: at its first key link or row
    (None) in an org the pass reads whole, else at `at.written_since()`."""
    return None if at.org in progress.whole else at.written_since()


def _at_namespace(at: Cursor, org: str, namespace: str) -> Cursor:
    """The start of a namespace in the sweep `at` is in."""
    return replace(at, org=org, namespace=namespace, leg=LEGS[0], after=())


async def relink_namespace(
    ch: Any, cursor: Cursor, *, pages: int | None = None, page: int = PAGE
) -> Progress:
    """Run the legs the cursor's namespace has left, for at most `pages` pages."""
    progress = Progress(cursor)
    progress.finished = await _relink_namespace(ch, progress, _Budget(pages=pages), page)
    return progress


async def _relink_namespace(ch: Any, progress: Progress, budget: _Budget, page: int) -> bool:
    """Run the legs the cursor's namespace has left. False when the budget ran out: the
    cursor then names the page to read next."""
    legs: dict[str, _Leg] = {
        TRIPLE_LINK_KEYS: _key_triple_links,
        PAIR_LINK_KEYS: _key_pair_links,
        TRIPLE_KEYS: _link_key_triples,
        PAIR_KEYS: _link_key_pairs,
        CARRIED: _link_carried,
        KEPT: _link_kept,
        DECLARED: _link_declared_pairs,
    }
    for leg in LEGS[LEGS.index(progress.cursor.leg) :]:
        if progress.cursor.leg != leg:
            progress.cursor = replace(progress.cursor, leg=leg, after=())
        while True:
            if budget.spent():
                return False
            at = progress.cursor
            read = await legs[leg](ch, at, progress, page)
            if not read.more:
                break
            progress.cursor = replace(at, after=read.after)
            pass_context.set_cursor(progress.cursor.text())
    return True


def _scope(cursor: Cursor) -> Any:
    return SimpleNamespace(org=cursor.org, namespace=cursor.namespace)


async def _key_triple_links(ch: Any, at: Cursor, progress: Progress, page: int) -> store.Page:
    return await _key_links(ch, store.TRIPLES, at, progress, page)


async def _key_pair_links(ch: Any, at: Cursor, progress: Progress, page: int) -> store.Page:
    return await _key_links(ch, store.PAIRS, at, progress, page)


async def _key_links(
    ch: Any, tables: store.LinkTables, at: Cursor, progress: Progress, page: int
) -> store.Page:
    """One slice of a key leg: the stored links after the cursor's row, `KEY_ROWS` of
    them for a page of `PAGE`. A slice with no link to key costs its one read. The
    others are keyed by one insert, and the read is made again over the same rows: the
    difference is what the pass keyed, and what it reads then are the links it left."""
    org, namespace, after = at.org, at.namespace, at.after[0] if at.after else ""
    read = await store.key_slice(
        ch, tables, org=org, namespace=namespace, after=after, limit=page * KEY_ROWS // PAGE
    )
    if not read.last:
        return store.Page(False, (), [])
    if read.unkeyed:
        await store.key_links(ch, tables, org=org, namespace=namespace, after=after, last=read.last)
        again = await store.key_slice(
            ch, tables, org=org, namespace=namespace, after=after, last=read.last
        )
        left = again.unkeyed
        progress.keyed += max(read.unkeyed - left, 0)
        progress.left += left
    return store.Page(True, (read.last,), [])


async def _link_key_triples(ch: Any, at: Cursor, progress: Progress, page: int) -> store.Page:
    read = await store.unlinked_page(
        ch,
        store.TRIPLES,
        org=at.org,
        namespace=at.namespace,
        after=at.after,
        limit=page,
        since=_since(at, progress),
    )
    if read.candidates:
        held = await _triples_held_by_key(ch, at, read.candidates)
        links = plan.key_triple_links(read.candidates, held)
        await triple_projections.link_rows(_scope(at), links, ch=ch)
        progress.found += len(links)
    return read


async def _triples_held_by_key(
    ch: Any, at: Cursor, candidates: list[plan.Candidate]
) -> dict[tfr.Triple, set[str]]:
    """The ids of the rows among `candidates` that hold each triple now by their key's
    link, as the write path judges a row with no link of its own."""
    triples = sorted({(c.fact[0], c.fact[1], c.fact[2]) for c in candidates})
    holders = await graph_holders.unlinked_holders(
        at.org, at.namespace, triples, ch=ch, rows=sorted({c.memory_id for c in candidates})
    )
    return {triple: {h.id for h in rows} for triple, rows in holders.items()}


async def _pairs_held_by_key(
    ch: Any, at: Cursor, candidates: list[plan.Candidate]
) -> set[tuple[str, str, str]]:
    return await projections.pairs_held_by_key(
        ch,
        org=at.org,
        namespace=at.namespace,
        pairs=[(c.fact[0], c.fact[1]) for c in candidates],
        rows=sorted({c.memory_id for c in candidates}),
    )


async def _link_key_pairs(ch: Any, at: Cursor, progress: Progress, page: int) -> store.Page:
    read = await store.unlinked_page(
        ch,
        store.PAIRS,
        org=at.org,
        namespace=at.namespace,
        after=at.after,
        limit=page,
        since=_since(at, progress),
    )
    candidates = read.candidates
    if not candidates:
        return read
    held = await _pairs_held_by_key(ch, at, candidates)
    owed = plan.rows_to_complete(candidates, held)
    if owed:
        # The rest of what those rows' keys name, which later pages hold: read and
        # judged before the rows' first link lands, and written with it.
        rest = await store.unlinked_of_rows(
            ch, store.PAIRS, org=at.org, namespace=at.namespace, rows=sorted(owed)
        )
        candidates = sorted({*candidates, *rest})
        held = await _pairs_held_by_key(ch, at, candidates)
    links = plan.key_pair_links(candidates, held)
    await _insert_pair_links(ch, at, links)
    progress.found += len(links)
    return read


async def _insert_pair_links(ch: Any, at: Cursor, links: list[plan.PairLink]) -> None:
    """Write `links`, every link of one row in one insert."""
    for batch in plan.batches(links, _INSERT):
        await store.insert_pair_links(
            ch,
            [
                projections.edge_row_link(
                    at.org,
                    at.namespace,
                    link.memory_id,
                    link.content_sha256,
                    link.pair,
                    key=link.key,
                )
                for link in batch
            ],
        )


async def _link_carried(ch: Any, at: Cursor, progress: Progress, page: int) -> store.Page:
    read = await store.rows_linking_another_value(
        ch,
        store.TRIPLES,
        org=at.org,
        namespace=at.namespace,
        after=at.after[0] if at.after else "",
        limit=page,
        since=_since(at, progress),
    )
    if read.candidates:
        scope = _scope(at)
        ids = sorted({c.memory_id for c in read.candidates})
        # What each row carries from a value it was revised from, then what a row
        # linked at no value holds by its key's link since it came back to life.
        held = await _triples_held_by_key(ch, at, read.candidates)
        carried = await triple_projections.link_carried_facts(scope, ids, ch=ch, two_step=True)
        links = plan.held_triple_links(read.candidates, held)
        await triple_projections.link_rows(scope, links, ch=ch)
        progress.found += carried + len(links)
    return read


async def _link_kept(ch: Any, at: Cursor, progress: Progress, page: int) -> store.Retired:
    read = await store.retired_page(
        ch,
        org=at.org,
        namespace=at.namespace,
        after=at.after,
        limit=page,
        since=_since(at, progress),
    )
    scope = _scope(at)
    # What the follow of each retirement links to the live end of its chain, read to
    # the end of any chain that ends, as the repair reads it.
    links = await triple_follow.kept_links(
        scope, read.pairs, ch=ch, hops=triple_follow.REPAIR_CHAIN_HOPS
    )
    have = await store.triple_links_of(
        ch, org=at.org, namespace=at.namespace, rows=sorted({link.memory_id for link in links})
    )
    owed = [
        link for link in links if (link.memory_id, link.content_sha256, link.triple) not in have
    ]
    await triple_projections.link_rows(scope, owed, ch=ch)
    progress.found += len(owed)
    return read


async def _link_declared_pairs(ch: Any, at: Cursor, progress: Progress, page: int) -> store.Page:
    read = await store.rows_linking_another_value(
        ch,
        store.PAIRS,
        org=at.org,
        namespace=at.namespace,
        after=at.after[0] if at.after else "",
        limit=page,
        since=_since(at, progress),
    )
    if read.candidates:
        values = await store.values_of(
            ch,
            org=at.org,
            namespace=at.namespace,
            rows=sorted({c.memory_id for c in read.candidates}),
        )
        # The stored entities a revision that sends none keeps for the value.
        named = {
            row: set_entities.declared_entities(
                set_entities.revision_entities(None, entities, parse_memory_value(value))
            )
            for row, (value, entities) in values.items()
        }
        links = plan.declared_pair_links(read.candidates, named)
        await _insert_pair_links(ch, at, links)
        progress.found += len(links)
    return read
