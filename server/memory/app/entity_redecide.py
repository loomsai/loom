"""The one-time pass: keys every stored name, repairs the graph rows written under joins
the map no longer agrees with, then flattens the map, heals the joins the identifier gate
refuses and joins spelling variants. Pure parts in `server.memory.domain.entity_redecide`.

The walk runs step by step across the deployment (every namespace's keys, then every
namespace's repair on the untouched map, then every namespace's sweep), once every live
replica runs the build that keys new names (`KEYS_MIGRATION`). It leaves out the orgs the
registry refuses and those whose registry row changed since it began; after it, a
catch-up runs the three steps for each such org that takes work again.

Every page read is fenced: the pass ends early when an unfinished erasure may reach the
namespace, or when its paging time is over. The repair deletes the old link rows in one
synchronous mutation per table per pass, after their replacements are inserted; the
cursor is saved only where no delete is pending, so a stop never loses a delete."""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import Collection, Coroutine, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any, Final, TypeVar

from server.auth.machines import fleet_at
from server.core import org_registry
from server.core.ch import sequential_reads, statement_timeout
from server.core.ch_params import FIELD_BYTES, chunks, rendered_width
from server.core.datetimes import naive_utc_now
from server.core.errors import BackendTimeoutError
from server.erasure.app import ledger_reads
from server.erasure.domain.scopes import may_cover
from server.memory.app import graph_support, graph_write_marks
from server.memory.app.projections import (
    edge_row_link,
    entity_edge_row,
    entity_triple_row,
    triple_row_link,
)
from server.memory.domain.entity_identity import NAMESPACE_LOOM, Facts, MapRow, gate_reason
from server.memory.domain.entity_redecide import (
    ACTOR,
    FLUSH_MARGIN_S,
    LINK_PAGE_IDS,
    MAX_PASS_S,
    PAGE,
    STEPS,
    SWEEP_HOPS,
    Cursor,
    Summary,
    fates,
    fitting,
    flatten,
    flush_bound,
    groups,
    variant_head,
)
from server.memory.domain.graph_quality import compact_canonical, identifier_kind
from server.memory.domain.past_time import start_before_end
from server.memory.domain.triple_provenance import classify, normalize
from server.memory.domain.triples_follow_rows import SortKey
from server.memory.domain.upstream import claim_text
from server.memory.store import entity_identity as identity_store
from server.memory.store import entity_repair as repair
from server.memory.store import entity_type_rows
from server.memory.store.entity_repair import EDGES, FIRST_ID, TRIPLES, LinkTable
from server.memory.store.rows import version_time
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

# The migration of `loom.entity_name_keys`: from it on, every replica keys the names it
# maps and stores names as written, so the walk sees everything an older build wrote.
KEYS_MIGRATION: Final = 240
# The source class of the rows the pass writes in `loom.entity_decisions`.
_SOURCE_CLASS: Final = "derived"
# The adapter of a re-derived triple whose old fact holds no row: the pass wrote it.
_ADAPTER: Final = "entity_redecide"
# not a setting: what a flush statement leaves of the pass deadline
_FLUSH_TAIL_S: Final = 30.0

_T = TypeVar("_T")
_Groups = dict[str, frozenset[str]]


@dataclass
class Progress:
    """What one pass did and where it stands. `waiting` names what an early end waits
    for ('fleet', 'mutation', 'erasure', 'relink'; '' for none), `fail_reason` a failing
    link-table mutation's reason."""

    cursor: Cursor
    waiting: str = ""
    fail_reason: str = ""
    keyed: int = 0
    repaired: int = 0
    not_rederived: int = 0
    residue: int = 0
    flattened: int = 0
    healed: int = 0
    rejoined: int = 0
    orgs_passed: list[str] = field(default_factory=list)


class _End(Exception):
    """Ends the pass early: it flushes what it holds and saves the cursor at the page it
    was about to read. `waiting` names what it waits for."""

    def __init__(self, waiting: str = "") -> None:
        super().__init__(waiting)
        self.waiting = waiting


@dataclass
class _Batch:
    """One link table's pending deletes: the namespaces they fall in and the endpoint
    hashes, each kept within one bound parameter of the delete."""

    scopes: dict[tuple[str, str], None] = field(default_factory=dict)
    ends: list[int] = field(default_factory=list)
    scope_bytes: int = 2
    end_bytes: int = 2

    def fits(self, scope: tuple[str, str], ends: Sequence[int]) -> bool:
        """Whether a page's entries fit what the batch has left; an empty batch takes any
        page, whose flush is then cut into several statements."""
        if not self.ends:
            return True
        added = 0 if scope in self.scopes else rendered_width(scope)
        return (
            self.scope_bytes + added <= FIELD_BYTES
            and self.end_bytes + sum(map(rendered_width, ends)) <= FIELD_BYTES
        )

    def add(self, scope: tuple[str, str], ends: Sequence[int]) -> None:
        if not ends:
            return
        if scope not in self.scopes:
            self.scopes[scope] = None
            self.scope_bytes += rendered_width(scope)
        self.ends.extend(ends)
        self.end_bytes += sum(map(rendered_width, ends))


@dataclass
class _Page:
    """What a repair page writes: each re-derived link with the link it replaces and its
    value, their new link rows, aggregates and type votes, the hashes of the old
    endpoints, and its counts."""

    rederived: list[tuple[dict[str, Any], dict[str, Any], dict[str, Any]]] = field(
        default_factory=list
    )
    links: list[dict[str, Any]] = field(default_factory=list)
    facts: list[dict[str, Any]] = field(default_factory=list)
    memories: list[dict[str, Any]] = field(default_factory=list)
    votes: dict[tuple[str, str], dict[str, str]] = field(default_factory=dict)
    ends: list[int] = field(default_factory=list)
    repaired: int = 0
    not_rederived: int = 0


async def run(ch: Any, cursor: Cursor, *, deadline: float) -> Progress:
    """Run the pass from `cursor` until it ends, early at the latest at the monotonic
    `deadline` less the margins its flush needs."""
    work = _Pass(ch, cursor, deadline)
    try:
        await work.run()
    except _End as end:
        await work.end(end.waiting)
    return work.progress


class _Pass:
    def __init__(self, ch: Any, cursor: Cursor, deadline: float) -> None:
        self.ch = ch
        self.progress = Progress(cursor)
        self.saved = cursor
        self.deadline = deadline
        self.flush_s = flush_bound(settings.ch_timeout_ddl_s, MAX_PASS_S)
        self.batches = {EDGES.name: _Batch(), TRIPLES.name: _Batch()}
        self.pending: list[dict[str, Any]] = []
        self.refused: list[str] = []

    @property
    def cursor(self) -> Cursor:
        return self.progress.cursor

    def _move(self, cursor: Cursor) -> None:
        """Stand at `cursor`; leave it for the next pass when no delete is pending."""
        self.progress.cursor = cursor
        if not self._pending():
            self.saved = cursor
            pass_context.set_cursor(cursor.text())

    def _pending(self) -> bool:
        return any(b.ends for b in self.batches.values())

    async def run(self) -> None:
        refused = await org_registry.work_refused()
        if refused is None:  # a shut cell gate: nothing may be taken
            return
        self.refused = refused
        if self.cursor.walked:
            await self._catch_up()
        else:
            await self._walk()

    async def _ready(self) -> None:
        """End the pass unless every replica keys names and no link-table mutation is
        unfinished (a flush that timed out, an erasure's)."""
        if not await fleet_at(self.ch, KEYS_MIGRATION):
            raise _End("fleet")
        unfinished, reason = await repair.link_mutations(self.ch)
        if unfinished:
            self.progress.fail_reason = reason
            raise _End("mutation")

    async def _walk(self) -> None:
        await self._ready()
        at = self.cursor
        if not at.t0:
            at = replace(
                at,
                t0=await repair.clock_ns(self.ch),
                total=await identity_store.namespace_count(self.ch),
                orgs_seq=org_registry.work_seq(),
                orgs_at=naive_utc_now().isoformat(),
            )
            self._move(at)
        changed = await org_registry.changed_since(at.orgs_seq, _at(at.orgs_at))
        skipped = frozenset(self.refused) | frozenset(changed)
        self.progress.orgs_passed = sorted(skipped)
        await self._steps(skipped=skipped)
        self._move(_restart(self.cursor, org="", step=STEPS[0], swept=0, walked=True))

    async def _catch_up(self) -> None:
        """Run the steps for each org whose registry row changed since the walk or the
        last catch-up began and that takes work now, in name order."""
        at = self.cursor
        listed = sorted(set(await org_registry.changed_since(at.orgs_seq, _at(at.orgs_at))))
        if at.catch_at:
            listed = [org for org in listed if org >= at.org]
        taking = [org for org in listed if org_registry.takes_work(org, self.refused)]
        self.progress.orgs_passed = [org for org in listed if org not in taking]
        if not taking:
            if at.catch_at:
                self._end_catch_up()
            return
        seq = org_registry.work_seq()
        if not at.catch_at:
            at = _restart(
                at,
                org=taking[0],
                step=STEPS[0],
                catch_at=naive_utc_now().isoformat(),
                catch_seq=seq,
            )
        # A catch-up's seq is the least its passes judged orgs by: a pass in another
        # process can judge by an older map. Saved before the waits, so health reads the
        # listed orgs as pending while the pass waits.
        self._move(replace(at, catch_seq=min(at.catch_seq, seq)))
        await self._ready()
        for org in taking:
            if org != self.cursor.org:
                self._move(_restart(self.cursor, org=org, step=STEPS[0]))
            await self._steps(within_org=True)
        self._end_catch_up()

    def _end_catch_up(self) -> None:
        at = self.cursor
        self._move(
            _restart(
                at,
                org="",
                step=STEPS[0],
                orgs_seq=at.catch_seq,
                orgs_at=at.catch_at,
                catch_seq=0,
                catch_at="",
            )
        )

    async def _steps(
        self, *, skipped: Collection[str] = frozenset(), within_org: bool = False
    ) -> None:
        """Run the steps from the cursor's on over the namespaces not yet swept: of the
        deployment but `skipped`'s orgs, or `within_org` of the cursor's org.
        The repair step's end flushes what it holds and ends the pass, so no sweep runs
        with deletes pending."""
        first = STEPS.index(self.cursor.step)
        for i, step in enumerate(STEPS[first:], start=first):
            await self._step(step, skipped, within_org)
            if i + 1 < len(STEPS):
                org = self.cursor.org if within_org else ""
                self._move(_restart(self.cursor, org=org, step=STEPS[i + 1], swept=0))
                if self._pending():
                    raise _End("")

    async def _step(self, step: str, skipped: Collection[str], within_org: bool) -> None:
        run_step = {"keys": self._keys, "repair": self._repair, "sweep": self._sweep}[step]
        while True:
            at = self.cursor
            if at.namespace:
                if await self._visits(step, at.org, at.namespace, skipped):
                    pass_context.set_namespace(at.namespace)
                    await run_step(at.org, at.namespace)
            nxt = await self._read(
                identity_store.next_namespace(
                    self.ch,
                    org=at.org,
                    namespace=at.namespace,
                    refused=() if within_org else skipped,
                    within_org=within_org,
                ),
                self._paging_end(step == "repair"),
            )
            if nxt is None:
                return
            swept = self.cursor.swept + (1 if at.namespace else 0)
            self._move(_restart(self.cursor, org=nxt[0], namespace=nxt[1], swept=swept))

    async def _visits(self, step: str, org: str, namespace: str, skipped: Collection[str]) -> bool:
        """Whether the step acts on the namespace: its org takes work and the sweep has
        not passed it. The repair skips a namespace with a summary row: its repair
        finished and the flush covering it returned. So a walk that starts again, as
        once its cursor expires with the status rows, writes nothing where it swept."""
        if org in skipped or not org_registry.takes_work(org, self.refused):
            if org_registry.gate_shut():
                raise _End("")  # the gate shut mid-pass: the next pass starts here
            return False
        row = await self._read(
            identity_store.pass_summary(self.ch, org=org, namespace=namespace),
            self._paging_end(step == "repair"),
        )
        if row is None:
            return True
        return step != "repair" and Summary.parse(row.reason).swept_at is None

    # --- paging ------------------------------------------------------------------------

    def _paging_end(self, repair_step: bool) -> float:
        """When the step stops starting pages: the repair keeps room to flush."""
        flush = self.flush_s if repair_step else 0.0
        return self.deadline - FLUSH_MARGIN_S - flush

    async def _gate(self, org: str, namespace: str, *, repair_step: bool) -> float:
        """Before a page read: end the pass when it is stopped, its paging time is over or
        an erasure may reach the namespace. The paging end for the page's reads."""
        pass_context.check_stop()
        end = self._paging_end(repair_step)
        if time.monotonic() >= end:
            raise _End("")
        if await self._erasing(org, namespace, end):
            raise _End("erasure")
        return end

    async def _erasing(self, org: str, namespace: str, end: float) -> bool:
        """Whether an unfinished erasure may reach the namespace: its own, a namespace
        list naming it, or any user's of the org. True when the ledger is not read."""
        try:
            with statement_timeout(max(end - time.monotonic(), 0.001)):
                rows = await ledger_reads.unfinished_reaching(
                    org,
                    namespace,
                    None,
                    int(time.time()),
                    ledger_reads.LEDGER_CLOCK_MARGIN_S,
                    skip_abandoned=True,
                )
        except Exception as e:  # noqa: BLE001 — an unread ledger fences the page
            log.warning("%s/%s: erasure ledger not read: %s", org, namespace, type(e).__name__)
            return True
        return any(may_cover(str(r["scope_type"]), str(r["scope_value"]), namespace) for r in rows)

    async def _read(self, read: Coroutine[Any, Any, _T], end: float) -> _T:
        """`read` under what is left of the paging time; a read cut there ends the pass,
        and the next pass reads that page again."""
        left = end - time.monotonic()
        if left <= 0:
            read.close()
            raise _End("")
        try:
            with statement_timeout(left):
                return await read
        except BackendTimeoutError:
            raise _End("") from None

    # --- step 1: keys ------------------------------------------------------------------

    async def _keys(self, org: str, namespace: str) -> None:
        while True:
            end = await self._gate(org, namespace, repair_step=False)
            after = self.cursor.after[0] if self.cursor.after else ""
            page = await self._read(
                identity_store.map_page(
                    self.ch, org=org, namespace=namespace, after=after, limit=PAGE
                ),
                end,
            )
            if not page:
                return
            rows = page[: fitting(self.cursor, [(r.mention,) for r in page])]
            named = sorted({n for r in rows for n in (r.mention, r.canonical)})
            await identity_store.insert_keys(
                self.ch, identity_store.key_rows(org, namespace, named)
            )
            self.progress.keyed += len(named)
            self._move(replace(self.cursor, after=(rows[-1].mention,)))
            if len(page) < PAGE and len(rows) == len(page):
                return

    # --- step 2: the repair ------------------------------------------------------------

    async def _repair(self, org: str, namespace: str) -> None:
        if not await graph_support.applies(org, namespace):
            raise _End("relink")
        end = await self._gate(org, namespace, repair_step=True)
        pairs = await self._read(
            repair.repair_pairs(self.ch, org=org, namespace=namespace, t0=self.cursor.t0), end
        )
        if not pairs:
            return
        by_name = groups(pairs)
        tables = ("edges", "triples", "memory")
        first = tables.index(self.cursor.table) if self.cursor.table in tables else 0
        for table in tables[first:]:
            if self.cursor.table != table:
                self._move(replace(self.cursor, table=table, after=()))
            if table == "memory":
                await self._residue(org, namespace, by_name)
            else:
                await self._links(EDGES if table == "edges" else TRIPLES, org, namespace, by_name)
        repaired, not_rederived, residue = self.cursor.counts
        rows = _summary_rows(
            org,
            namespace,
            Summary(repaired, not_rederived, residue),
            naive_utc_now(),
        )
        if self._pending():
            self.pending += rows  # written once the flush covering its pages returns
        else:
            await identity_store.insert_decision_rows(self.ch, rows)

    async def _links(self, table: LinkTable, org: str, namespace: str, by_name: _Groups) -> None:
        batch = self.batches[table.name]
        while True:
            end = await self._gate(org, namespace, repair_step=True)
            after = self.cursor.after[0] if self.cursor.after else FIRST_ID
            ids = await self._read(
                repair.page_ids(
                    self.ch,
                    table,
                    org=org,
                    namespace=namespace,
                    t0=self.cursor.t0,
                    after=after,
                    limit=LINK_PAGE_IDS,
                ),
                end,
            )
            if not ids:
                return
            links = await self._read(
                repair.link_rows(self.ch, table, org=org, namespace=namespace, ids=ids), end
            )
            texts = await self._read(
                repair.value_texts(
                    self.ch,
                    org=org,
                    namespace=namespace,
                    values=[
                        (
                            (
                                str(r["agent"]),
                                str(r["user_id"]),
                                str(r["session_id"]),
                                str(r["memory_key"]),
                            ),
                            str(r["id"]),
                            str(r["sha"]),
                        )
                        for r in links
                    ],
                ),
                end,
            )
            page = _judge(table, links, texts, by_name)
            scope = (org, namespace)
            if not batch.fits(scope, page.ends):
                raise _End("")  # the flush runs; the next pass starts at this page
            # The old facts' rows, and the new facts' for the markers they already hold.
            facts = sorted(
                {_link_names(table, r) for old, new, _value in page.rederived for r in (old, new)}
            )
            seen = await self._read(
                repair.observations(self.ch, table, org=org, namespace=namespace, facts=facts),
                end,
            )
            _add_rows(page, table, org, namespace, seen)
            await self._insert(table, org, namespace, ids, page, end)
            batch.add(scope, page.ends)
            self.progress.repaired += page.repaired
            self.progress.not_rederived += page.not_rederived
            repaired, not_rederived, residue = self.cursor.counts
            counts = (repaired + page.repaired, not_rederived + page.not_rederived, residue)
            self._move(replace(self.cursor, after=(ids[-1],), counts=counts))
            if len(ids) < LINK_PAGE_IDS:
                return

    async def _insert(
        self,
        table: LinkTable,
        org: str,
        namespace: str,
        ids: Sequence[str],
        page: _Page,
        end: float,
    ) -> None:
        """A page's re-derived links, aggregates and the type votes their old names had
        from the same values. The votes are read before the first insert, so a read cut
        at the paging `end` leaves the page unwritten."""
        votes: list[dict[str, Any]] = []
        if page.votes:
            old = sorted({y for renamed in page.votes.values() for y in renamed})
            votes = await self._read(
                repair.type_rows(self.ch, org=org, namespace=namespace, names=old, ids=list(ids)),
                end,
            )
        await repair.insert_rederived(
            self.ch, table, links=page.links, facts=page.facts, memories=page.memories
        )
        rows = []
        for v in votes:
            mid, sha = str(v.pop("id")), str(v.pop("sha"))
            renamed = page.votes.get((mid, sha), {})
            if v["entity"] in renamed:
                entity = renamed[v["entity"]]
                rows.append(
                    {
                        **v,
                        "org": org,
                        "namespace": namespace,
                        "entity": entity,
                        "memory_id": mid,
                        "content_sha256": sha,
                    }
                )
        if rows:
            await entity_type_rows.insert_rows(self.ch, rows)

    async def _residue(self, org: str, namespace: str, by_name: _Groups) -> None:
        """Count the heads search still serves whose names a join gave them: their text
        names exactly one other name of the group and not the one they hold."""
        while True:
            end = await self._gate(org, namespace, repair_step=True)
            keys = await self._read(
                repair.residue_keys(
                    self.ch,
                    org=org,
                    namespace=namespace,
                    t0=self.cursor.t0,
                    after=self.cursor.after,
                    limit=PAGE,
                ),
                end,
            )
            if not keys:
                return
            taken = keys[: fitting(self.cursor, keys)]
            heads = await self._read(
                repair.residue_heads(self.ch, org=org, namespace=namespace, keys=taken), end
            )
            found = sum(1 for value, entities in heads if _rederives(value, entities, by_name))
            self.progress.residue += found
            repaired, not_rederived, residue = self.cursor.counts
            counts = (repaired, not_rederived, residue + found)
            self._move(replace(self.cursor, after=taken[-1], counts=counts))
            if len(keys) < PAGE and len(taken) == len(keys):
                return

    # --- step 3: the sweep -------------------------------------------------------------

    async def _sweep(self, org: str, namespace: str) -> None:
        if self.cursor.table != "variants":
            await self._flatten(org, namespace)
            self._move(replace(self.cursor, table="variants", after=()))
        with sequential_reads():
            await self._variants(org, namespace)
            graph_write_marks.note_write(org, namespace)
            end = self._paging_end(False)
            healed, variant_groups = await self._read(
                repair.sweep_counts(self.ch, org=org, namespace=namespace), end
            )
            row = await self._read(
                identity_store.pass_summary(self.ch, org=org, namespace=namespace), end
            )
        before = Summary.parse(row.reason) if row is not None else Summary()
        swept_at = naive_utc_now()
        summary = Summary(
            before.repaired_rows or 0,
            before.not_rederived or 0,
            before.residue_rows or 0,
            healed,
            variant_groups,
            swept_at.isoformat(),
        )
        # Above the repair's row whatever the clocks of the processes that wrote them.
        rows = _summary_rows(
            org, namespace, summary, swept_at, after=row.version if row is not None else 0
        )
        await identity_store.insert_decision_rows(self.ch, rows)

    async def _flatten(self, org: str, namespace: str) -> None:
        """Flatten chains, end cycles at their smallest name and heal the joins the gate
        refuses, page by page. These writes leave every name's head where it was, so
        pages in any order, or two runners, write the same rows."""
        while True:
            end = await self._gate(org, namespace, repair_step=False)
            after = self.cursor.after[0] if self.cursor.after else ""
            page = await self._read(
                identity_store.map_page(
                    self.ch, org=org, namespace=namespace, after=after, limit=PAGE
                ),
                end,
            )
            if not page:
                return
            rows = page[: fitting(self.cursor, [(r.mention,) for r in page])]
            facts = await self._chain(org, namespace, rows, end)
            plan = flatten(facts, [(r.mention, r.canonical) for r in rows])
            now = naive_utc_now()
            entries = [
                row
                for m, partner in plan.separated
                for row in identity_store.decision_rows(
                    org=org,
                    namespace=namespace,
                    decision_id=str(
                        uuid.uuid5(NAMESPACE_LOOM, f"{org}\x1f{namespace}\x1f{m}\x1f{partner}")
                    ),
                    kind="upgrade_separated",
                    entity=m,
                    other=partner,
                    gate_reason=gate_reason(m, partner) or "",
                    actor=ACTOR,
                    source_class=_SOURCE_CLASS,
                    decided_at=now,
                    version=time.time_ns(),
                )
            ]
            # Entries first: a self row with no entry would leave a join no later run finds.
            await identity_store.insert_decision_rows(self.ch, entries)
            await identity_store.insert_map_rows(
                self.ch,
                [_rewritten(org, namespace, facts.forward[m], c) for m, c in plan.rows.items()],
            )
            self.progress.healed += len(plan.separated)
            self.progress.flattened += len(plan.rows)
            self._move(replace(self.cursor, after=(rows[-1].mention,)))
            if len(page) < PAGE and len(rows) == len(page):
                return

    async def _chain(self, org: str, namespace: str, rows: Sequence[MapRow], end: float) -> Facts:
        """The page's rows and the rows of every name they lead to, one point read per
        round until no name is new, at most `SWEEP_HOPS` rounds."""
        forward = {r.mention: r for r in rows}
        seen = set(forward)
        todo = {r.canonical for r in rows} - seen
        for _ in range(SWEEP_HOPS):
            if not todo:
                break
            seen |= todo
            found = await self._map_rows(org, namespace, todo, end)
            forward.update(found)
            todo = {r.canonical for r in found.values()} - seen
        return Facts(forward=forward)

    async def _map_rows(
        self, org: str, namespace: str, wanted: Collection[str], end: float
    ) -> dict[str, MapRow]:
        found: dict[str, MapRow] = {}
        for part in chunks(sorted(wanted)):
            found.update(
                await self._read(
                    identity_store.map_rows(self.ch, org=org, namespace=namespace, names=part), end
                )
            )
        return found

    async def _variants(self, org: str, namespace: str) -> None:
        """Join the heads that share a compact form to the largest star, page by page.
        Every read is sequential (the caller's scope): the phase acts on rows the flatten
        has just written."""
        held = await self._held(org, namespace)
        while True:
            end = await self._gate(org, namespace, repair_step=False)
            after = self.cursor.after[0] if self.cursor.after else ""
            page = await self._read(
                identity_store.map_page(
                    self.ch, org=org, namespace=namespace, after=after, limit=PAGE
                ),
                end,
            )
            if not page:
                return
            rows = page[: fitting(self.cursor, [(r.mention,) for r in page])]
            keys = sorted(
                {
                    compact_canonical(r.mention)
                    for r in rows
                    if r.mention == r.canonical and not identifier_kind(r.mention)
                }
                - {""}
            )
            for key, heads in (await self._heads(org, namespace, keys, end)).items():
                await self._join(org, namespace, key, heads, held)
            self._move(replace(self.cursor, after=(rows[-1].mention,)))
            if len(page) < PAGE and len(rows) == len(page):
                return

    async def _held(self, org: str, namespace: str) -> frozenset[str]:
        """The heads of the stars a person decision names a name of: the phase never
        joins them."""
        end = self._paging_end(False)
        decisions = await self._read(
            identity_store.namespace_decisions(self.ch, org=org, namespace=namespace), end
        )
        person = {n for d in decisions for n in d.decision().names()}
        own = await self._map_rows(org, namespace, person, end)
        return frozenset(own[n].canonical if n in own else n for n in person)

    async def _heads(
        self, org: str, namespace: str, keys: Sequence[str], end: float
    ) -> dict[str, list[str]]:
        """Each compact key's heads: the names filed under it that are their own head."""
        filed: dict[str, set[str]] = {}
        for part in chunks([("c", k) for k in keys]):
            for _kind, key, _clen, name in await self._read(
                identity_store.candidates_by_point(
                    self.ch, org=org, namespace=namespace, windowed=(), plain=part
                ),
                end,
            ):
                filed.setdefault(key, set()).add(name)
        own = await self._map_rows(org, namespace, {n for ns in filed.values() for n in ns}, end)
        heads = {
            key: sorted(n for n in found if n in own and own[n].canonical == n)
            for key, found in sorted(filed.items())
        }
        return {key: found for key, found in heads.items() if len(found) > 1}

    async def _join(
        self, org: str, namespace: str, key: str, heads: Sequence[str], held: frozenset[str]
    ) -> None:
        """Join one key's heads to its largest star: every member read before any write,
        members re-pointed a page at a time, each smaller head's own row last."""
        pages: dict[str, list[list[str]]] = {}
        for head in heads:
            pages[head] = []
            after = ""
            while True:
                end = await self._gate(org, namespace, repair_step=False)
                found, after = await self._read(
                    identity_store.members_page(
                        self.ch, org=org, namespace=namespace, head=head, after=after, limit=PAGE
                    ),
                    end,
                )
                if found:
                    pages[head].append(found)
                if not after:
                    break
        members = {h: [m for page in pages[h] for m in page] for h in heads}
        star_names = {n for h in heads for n in (h, *members[h])}
        degree: dict[str, int] = {}
        for part in chunks(sorted(star_names)):
            degree.update(
                await self._read(
                    identity_store.degree(self.ch, org=org, namespace=namespace, names=part),
                    self._paging_end(False),
                )
            )
        weight = {h: sum(degree.get(n, 0) for n in (h, *members[h])) for h in heads}
        largest = variant_head(heads, weight, members, held)
        if largest is None:
            return
        smaller = [h for h in heads if h != largest]
        for head in smaller:
            for page in pages[head]:
                await identity_store.insert_map_rows(
                    self.ch, [_variant(org, namespace, m, largest) for m in page]
                )
                self.progress.rejoined += len(page)
        await identity_store.insert_map_rows(
            self.ch, [_variant(org, namespace, h, largest) for h in smaller]
        )
        self.progress.rejoined += len(smaller)
        log.debug("%s/%s: variants of %r joined to %r", org, namespace, key, largest)

    # --- the end -----------------------------------------------------------------------

    async def end(self, waiting: str) -> None:
        """End early: flush what the batches hold, then save the cursor and write the
        summaries the flush covered. A flush that does not finish saves nothing."""
        self.progress.waiting = waiting
        if not await self._flush():
            self.progress.cursor = self.saved
            return
        if self.pending:
            await identity_store.insert_decision_rows(self.ch, self.pending)
            self.pending = []
        self._move(self.cursor)

    async def _flush(self) -> bool:
        """Delete the old link rows the batches name, edges then triples, each statement
        waited for on every replica. False when one timed out or had no time left."""
        ran = False
        for table in (EDGES, TRIPLES):
            batch = self.batches[table.name]
            for part in chunks(batch.ends):
                bound = min(self.flush_s, self.deadline - time.monotonic() - _FLUSH_TAIL_S)
                if bound <= 0:
                    if ran:
                        self.progress.waiting = "mutation"
                    return False
                try:
                    with statement_timeout(bound):
                        await repair.delete_ends(
                            self.ch, table, scopes=list(batch.scopes), ends=part
                        )
                except BackendTimeoutError:
                    self.progress.waiting = "mutation"
                    return False
                ran = True
            # A mutation is no insert, which the graph-write mark misses: noted here, so
            # no remembered walk serves a deleted link.
            for org, namespace in batch.scopes:
                graph_write_marks.note_write(org, namespace)
            self.batches[table.name] = _Batch()
        return True


def _at(text: str) -> datetime:
    return datetime.fromisoformat(text)


def _restart(cursor: Cursor, **changes: Any) -> Cursor:
    """`cursor` at the start of a namespace walk: no namespace, place or counts in hand."""
    start: dict[str, Any] = {"namespace": "", "table": "", "after": (), "counts": (0, 0, 0)}
    return replace(cursor, **{**start, **changes})


def _summary_rows(
    org: str, namespace: str, summary: Summary, at: datetime, *, after: int = 0
) -> list[dict[str, Any]]:
    """The namespace's `pass_summary` row, at a version above `after`."""
    return identity_store.decision_rows(
        org=org,
        namespace=namespace,
        decision_id=str(uuid.uuid5(NAMESPACE_LOOM, f"{org}\x1f{namespace}\x1fentity-redecide")),
        kind="pass_summary",
        entity="",
        reason=summary.text(),
        actor=ACTOR,
        source_class=_SOURCE_CLASS,
        decided_at=at,
        version=max(time.time_ns(), after + 1),
    )


def _rewritten(org: str, namespace: str, row: MapRow, canonical: str) -> dict[str, Any]:
    """A flattened join keeps its strategy and confidence; a cut one is a self row."""
    if canonical == row.mention:
        return identity_store.map_row(
            org, namespace, row.mention, row.mention, strategy="self", created_at=row.created_at
        )
    return identity_store.map_row(
        org,
        namespace,
        row.mention,
        canonical,
        strategy=row.strategy,
        confidence=row.confidence,
        created_at=row.created_at,
    )


def _variant(org: str, namespace: str, mention: str, head: str) -> dict[str, Any]:
    return identity_store.map_row(org, namespace, mention, head, strategy="variant")


def _rederives(value: str, entities: Sequence[str], by_name: _Groups) -> bool:
    """Whether a stored value holds a group's name its text does not name while naming
    exactly one other name of the group."""
    fate = fates(claim_text(value), entities, by_name)
    return any(z not in (None, name) for name, z in fate.items())


def _judge(
    table: LinkTable,
    links: Sequence[dict[str, Any]],
    texts: dict[tuple[str, str], dict[str, Any]],
    by_name: _Groups,
) -> _Page:
    """Re-derive each link row's endpoints from its own value's text, judged once per
    value. A row with a qualifying endpoint gets one new row with each substituted, once
    per value however many of its rows re-derive to it, and each (value, old endpoint)
    hash goes to the delete batch once. A link the value already stores is written again
    with its aggregates: a page a stopped pass read can have stored the link without
    them, and reads reach a link through its aggregates. A row whose two ends would
    become one name is left as stored and counted as not re-derived: the value would be
    left with no link of its own, and a read would then judge it by its key's old link.
    So is a row whose value no stored version holds (an erasure or retention removed
    it): it names no row and supports no read."""
    a, b = table.ends
    page = _Page()
    added: set[tuple[str, ...]] = set()
    rows_of: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for r in links:
        rows_of.setdefault((str(r["id"]), str(r["sha"])), []).append(r)
    ends: dict[int, None] = {}
    for (mid, sha), rows in rows_of.items():
        value = texts.get((mid, sha))
        if value is None:
            page.not_rederived += sum(1 for r in rows if r[a] in by_name or r[b] in by_name)
            continue
        text = claim_text(str(value["value"]))
        fate = fates(text, {str(r[end]) for r in rows for end in (a, b)}, by_name)
        for r in rows:
            held = {end: str(r[end]) for end in (a, b)}
            judged = {end: fate[name] for end, name in held.items() if name in fate}
            new = {end: z for end, z in judged.items() if z is not None and z != held[end]}
            renamed = {**held, **new}
            collapsed = bool(new) and renamed[a] == renamed[b]
            page.not_rederived += None in judged.values() or collapsed
            if not new or collapsed:
                continue
            page.repaired += 1
            ends.update((int(r["end_a"] if end == a else r["end_b"]), None) for end in new)
            page.votes.setdefault((mid, sha), {}).update({held[e]: z for e, z in new.items()})
            if table is EDGES:
                renamed[a], renamed[b] = sorted((renamed[a], renamed[b]))
            link = {**r, **renamed}
            names = (mid, sha, *_link_names(table, link))
            if names not in added:
                added.add(names)
                page.rederived.append((r, link, value))
    page.ends = list(ends)
    return page


def _add_rows(
    page: _Page,
    table: LinkTable,
    org: str,
    namespace: str,
    seen: Mapping[tuple[str, ...], Sequence[dict[str, Any]]],
) -> None:
    """The page's re-derived link rows with their aggregate rows, from the stored rows
    `seen` of their old and new facts. Each aggregate stands as the old link's did for
    the same value (`_observation`). A fact stated again after its close (an Undo, a
    restore, the single-valued settle: `graph_undo.restate_facts`) gets a marker row of
    its own (`restore_id`), and the value's row stays closed: each marker of the old
    fact seen from the second the value's row was seen goes to the new fact too, as
    stored, so the value stays current under its new name. A fact holds one marker per
    restore, as `restate_facts` writes them, so a restore the new fact already holds a
    marker of, stored or carried, adds none."""
    now = naive_utc_now()
    restores: dict[tuple[str, ...], set[str]] = {}
    for old, link, value in page.rederived:
        rows = seen.get(_link_names(table, old), ())
        observed = _observation(table, [o for o in rows if not o["restore_id"]], value)
        _add_link(page, table, org, namespace, link, value, observed, now)
        new = _link_names(table, link)
        held = restores.setdefault(new, {str(o["restore_id"]) for o in seen.get(new, ())})
        for marker in rows:
            restore = str(marker["restore_id"])
            # To the second: the settle dates its marker at the close's second, which can
            # be the second the value's row was seen in.
            if restore and restore not in held and marker["seen"] >= observed["last_seen"]:
                held.add(restore)
                page.facts.append(_fact_row(table, org, namespace, link, value, marker))


def _observation(
    table: LinkTable, old: Sequence[dict[str, Any]], value: dict[str, Any]
) -> dict[str, Any]:
    """How the old link's fact stands for `value`: of the old fact's write rows `old`
    (no marker), the one the value's write stored, with the start the writer gave it and
    seen nearest the value's first version; else the row the writer would store at that
    version, written by the pass. Its interval, close, times and weight carry over, so a
    value a later one superseded stays superseded under its new name, and a triple's
    confidence and adapter, so an operator still expires it by its extractor."""
    written = version_time(int(value["version"]))
    start = value.get("valid_at")
    if table is TRIPLES and start is None:
        # A triple without its own start starts at its anchor, as the writer dates it.
        start = start_before_end(value.get("temporal_anchor"), value.get("valid_to"))
    if old:
        return min(old, key=lambda o: (o["valid_from"] != start, abs(o["seen"] - written)))
    return {
        "valid_from": start,
        "valid_to": value.get("valid_to"),
        "invalid_at": None,
        "closed_by": "",
        "seen": written,
        "last_seen": written.replace(microsecond=0),
        "co_occur": 1,
        "restore_id": "",
        "confidence": float(value.get("confidence") or 1.0),
        "adapter_name": _ADAPTER,
    }


def _add_link(
    page: _Page,
    table: LinkTable,
    org: str,
    namespace: str,
    r: dict[str, Any],
    value: dict[str, Any],
    observed: dict[str, Any],
    now: datetime,
) -> None:
    """A re-derived link row `r` with its aggregate rows, as the projection writes them,
    the aggregate standing as `observed` does (`_fact_row`). Its key link is seen `now`,
    when it lands, as a replay's is: the relink worker reads the key links seen since its
    last sweep."""
    mid, sha = str(r["id"]), str(r["sha"])
    key = SortKey(str(r["agent"]), str(r["user_id"]), str(r["session_id"]), str(r["memory_key"]))
    page.facts.append(_fact_row(table, org, namespace, r, value, observed))
    if table is EDGES:
        pair = (str(r["entity_a"]), str(r["entity_b"]))
        page.links.append(edge_row_link(org, namespace, mid, sha, pair, key=key))
        page.memories.append(
            {
                "org": org,
                "namespace": namespace,
                "entity_a": pair[0],
                "entity_b": pair[1],
                "memory_key": key.memory_key,
                "seen_at": now,
            }
        )
        return
    s, v, o = str(r["subject"]), str(r["relation"]), str(r["object"])
    page.links.append(
        triple_row_link(org, namespace, mid, sha, (s, v, o), key=key, inferred=bool(r["inferred"]))
    )
    page.memories.append(
        {
            "org": org,
            "namespace": namespace,
            "subject": s,
            "relation": v,
            "object": o,
            "memory_key": key.memory_key,
            "seen_at": now.replace(microsecond=0),
            "confidence": float(observed["confidence"]),
            "adapter_name": str(observed["adapter_name"]),
        }
    )


def _fact_row(
    table: LinkTable,
    org: str,
    namespace: str,
    r: dict[str, Any],
    value: dict[str, Any],
    observed: Mapping[str, Any],
) -> dict[str, Any]:
    """The aggregate row of the re-derived link `r`, dated, closed, seen and weighed as
    the stored row `observed` is, and a marker when that row is one. A triple's
    provenance is judged again: the writer judged the old name, which the text does not
    name."""
    stood = {
        "valid_from": observed["valid_from"],
        "valid_to": observed["valid_to"],
        "co_occur": int(observed["co_occur"]),
        "restore_id": str(observed["restore_id"]),
    }
    if table is EDGES:
        pair = (str(r["entity_a"]), str(r["entity_b"]))
        fact = entity_edge_row(org, namespace, *pair, last_seen=observed["last_seen"], **stood)
        return {**fact, "invalid_at": observed["invalid_at"], "closed_by": observed["closed_by"]}
    s, v, o = str(r["subject"]), str(r["relation"]), str(r["object"])
    fact = entity_triple_row(
        org,
        namespace,
        s,
        v,
        o,
        provenance=classify(s, o, normalize(claim_text(str(value["value"])))),
        confidence=float(observed["confidence"]),
        adapter_name=str(observed["adapter_name"]),
        last_seen=observed["last_seen"],
        seen_at=observed["seen"],
        **stood,
    )
    return {**fact, "invalid_at": observed["invalid_at"]}


def _link_names(table: LinkTable, row: dict[str, Any]) -> tuple[str, ...]:
    a, b = table.ends
    if table is TRIPLES:
        return (str(row[a]), str(row["relation"]), str(row[b]))
    return (str(row[a]), str(row[b]))
