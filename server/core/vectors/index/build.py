"""The build of a namespace's vector index: what one pass decides and does, for any
source table. A plane hands it a `Plane`: its `IndexSpec`, its `IndexStore` (the
statements on its source and index tables), its `BuildHooks` (the erasure steps, the
embedder's model and the worker's pass context, none of which core may import) and its
own rules: the batch size, the spare keys of a search, its key and its dead-row bound.

Writes keep an index complete from the moment a namespace's method is `hnsw`. The
build copies what was there before, waits until ClickHouse's merges have built the
graphs, checks the result on the namespace's own vectors, and drops the partitions
when the index is turned off, erased or stale. It is the only writer of the `build`
slot, and a `ready` row it wrote in the last ten minutes is the one thing that says an
index is whole: a pass that cannot read the fleet, the state or the parts writes none.
The row says so of the reset, the model and the width it names (`IndexState.names`),
so a reset written beside it, before or after, leaves a row that vouches for nothing.

Every decision is made from rows: the state table, the `build` row's `detail` (the
phase, the cursor, the counts) and ClickHouse's own clock, which computes every age.
Nothing is kept between passes, so another process continues a build where the row
says it is. Two passes that overlap are harmless: the fill copies only rows the index
lacks, a partition drop of an empty partition does nothing, and a row two fills both
inserted fails the uniqueness check, which starts the build again. A pass that was
stopped, or whose process no longer holds a fresh lease, writes and drops nothing more.

A namespace's turn, by its `build` row:

- none, `off`, `queued`, or one that names another reset, model or width: begin. A
  build that begins with no partitions to drop (no row, `off` or `queued`) begins
  only in a free build slot (`budget.Flights`); without one it writes `queued`, once,
  and the oldest queued build takes the next free slot. Any other begins at once: a
  `building` row holds its slot already, and the partitions of a held, failed or ready
  index hold copies that writers made, which the build drops. The build writes
  `building`, waits in later turns until no search still reads the index under the
  state it held and no earlier fill statement can still commit, drops the namespace's
  partitions, copies its live rows in batches along the store's cursor, walks them
  again once every writer writes index rows, until a walk copies nothing, waits for
  the graphs, then checks: every key once, the graphs' loaded bytes within the memory
  budget and the org's share of it (`budget.Room`), recall against the exact scan. The
  first check that fits the budget loads the graphs once and keeps the cache's growth
  in place of the model when the two agree (`budget.observe`). A build past the budget
  or the share writes `held` and drops nothing: its partitions stay, writers keep
  copying into them, and each pass takes the checks again.
- `held`: the checks again, in a pass that has time for them: the room other indexes
  take can come back. A held build that fits goes on to the recall check in a free
  build slot, and stays held while none is free. A row that a build of the release
  before this one wrote as failed for the index cache is read as held.
- `ready`: verify. A process below the migration that beat since the stamp starts
  the build again once it is gone. A stamp older than ten minutes goes back to the
  catch-up walk before the row says `ready` again. Otherwise the pass reads the
  parts, runs one candidate read, which keeps the graph loaded, and writes the row
  again with the graphs' loaded bytes; an index whose graphs grew past the budget
  keeps serving, and only new builds are held. Hourly it also audits: a purge request
  newer than the build's start, or a windowed one whose `due_at` has passed, begins
  the build again, rows the index lacks are copied and counted, and dead rows past the
  plane's bound start the build again.
- `failed`: for the recall check, nothing, until a newer reset. A purge request newer
  than the build's start, or a windowed one whose `due_at` has passed, begins the
  build again once the build is an audit period old; so it does a held build's.

A reset whose partition drop is still to come belongs to an erasure: the build waits
for the erasure's second reset.

With every index turned off for the deployment (`budget.switched_off`: the memory
budget is 0) no namespace takes one of those turns. Each whose method is `hnsw` is
taken to `off` instead (`disable`): a `building` row first, then the partition drop
once no search and no write that began before that row can still run. Turned on
again, the build begins from `off`.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Collection, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from server.core import instances, org_registry
from server.core.ch import get_client, own_write_reads, write_limit_s
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.vectors.index import budget
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.core.vectors.index.domain import IndexSpec, IndexState

log = logging.getLogger(__name__)

# No batch, check or audit starts after this long in a pass.
# not a setting: the work a pass starts is bounded by it.
PASS_BUDGET_SECONDS = 100.0
# The worker's interval, as its registry row names it.
# not a setting: the pass deadline is derived from it.
PASS_INTERVAL_SECONDS = 60.0
# A ready index is stamped by one pass and read at the start of the next, when its
# stamp is as old as that pass was long plus the interval. The deadline keeps that
# inside the stamp's freshness, with the longest statement a turn may start to spare.
MAX_PASS_SECONDS = vi.STAMP_FRESH_SECONDS - PASS_INTERVAL_SECONDS - vi.FILL_TIME_LIMIT_SECONDS
_CURSOR = "cursor"
# The rows the walks copied since the build began or the index was last audited.
_INSERTED = "inserted"
# The sums of the counts of the ranges a walk has passed, and what a recall check that
# a pass's budget cut kept: the sampled keys still to search and what the others found.
_COUNTED = "counted"
_RECALL = "recall"
# The copied count a catch-up walk began with: the walk copied rows when the count has
# moved on since, whichever passes walked it.
_WALK_FROM = "walk_from"
# The part sizes the observed loaded bytes are of: merges that change the parts send
# the count back to the model.
_OBSERVED_PARTS = "observed_parts"
# What a held row must already say for a pass that holds the build again to write
# nothing: the setting and the graphs' figure, with how it was counted.
_HELD_KEYS = (vi.LIMIT, vi.GRAPH_BYTES, vi.LOADED_BY)
# The `build` rows whose partitions may hold index rows: a build begun from one drops
# them, and one begun from any other value has none to drop.
_HOLDS_PARTITIONS = (vi.BUILDING, vi.HELD, vi.READY, vi.FAILED)
# What a build in progress keeps in the `detail` and a `ready` row does not hold.
_PROGRESS_KEYS = ("phase", _CURSOR, _INSERTED, _COUNTED, _WALK_FROM)
# The times of a `build` row's `detail`, each written by ClickHouse from its own clock.
_TIMES = (vi.FILL_STARTED_AT, *vi.BUILD_TIMES)

# A source row's key in a namespace's index, as the store gives it. The build passes
# keys back to the store and compares them; it reads nothing inside one.
Key = Any


class IndexStore(Protocol):
    """The statements the build sends on a plane's source and index tables. A walk
    moves along the store's cursor, a string the store orders rows by."""

    async def batch_end(
        self, org: str, namespace: str, *, model: str, after: str, rows: int
    ) -> tuple[str, bool]: ...

    async def missing(
        self, org: str, namespace: str, *, model: str, dim: int, after: str, upto: str
    ) -> int: ...

    async def fill(
        self, org: str, namespace: str, *, model: str, dim: int, after: str, upto: str, rows: int
    ) -> None: ...

    async def counts(
        self, org: str, namespace: str, *, model: str, after: str, upto: str | None
    ) -> dict[str, int]: ...

    async def parts(self, org: str, namespace: str, *, model: str) -> dict[str, Any]: ...

    async def sample(self, org: str, namespace: str, *, model: str, vectors: int) -> list[Key]: ...

    async def held_keys(
        self, org: str, namespace: str, *, model: str, keys: Sequence[Key]
    ) -> int: ...

    async def nearest_keys(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        of: Key,
        count: int,
        candidate_list: int,
        seconds: int,
        keys: int,
    ) -> dict[Key, float]: ...

    async def exact_neighbours(
        self, org: str, namespace: str, *, model: str, dim: int, of: Key, count: int
    ) -> dict[Key, float]: ...

    async def candidates_of_stored(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        of: Key,
        count: int,
        candidate_list: int,
        seconds: int,
    ) -> list[dict[str, Any]]: ...

    async def orphans(self) -> list[tuple[str, str]]: ...

    async def load_probe(
        self,
        org: str,
        namespace: str,
        *,
        model: str,
        of: Key,
        count: int,
        candidate_list: int,
        seconds: int,
    ) -> str: ...


@dataclass(frozen=True)
class BuildHooks:
    """The plane's own steps, which core reaches only through these callables."""

    # The erasure step's partition drop of a namespace, and its delete of a `build` row
    # that has no `method` row beside it.
    drop: Callable[[str, str], Awaitable[object]]
    delete_build_row: Callable[[str, str], Awaitable[None]]
    # The serving embedder's model name.
    model: Callable[[], str]
    # The worker's pass context.
    check_stop: Callable[[], None]
    note_failure: Callable[[BaseException, str], None]
    resume_cursor: Callable[[], str]
    set_cursor: Callable[[str], None]


@dataclass(frozen=True)
class Plane:
    """One plane's index, as the build takes it."""

    spec: IndexSpec
    store: IndexStore
    hooks: BuildHooks
    # The rows one fill statement copies, about.
    batch_rows: int
    # The keys a reader of the candidates takes beyond its page.
    spare_keys: int
    # A key as a `build` row's `detail` holds it, read back.
    parse_key: Callable[[Any], Key]
    # Whether the index is to be built again from an empty partition, from the counts
    # of the last walk (`COUNT_NAMES`): a key held twice, or dead rows past the
    # plane's bound.
    worn: Callable[[dict[str, int], IndexState], bool]
    # Every index of the deployment: their graphs share ClickHouse's index cache, so
    # the memory budget counts them all, and their builds share the build slots.
    indexes: tuple[IndexSpec, ...]


@dataclass
class Pass:
    """What one pass read once, for every namespace's turn."""

    plane: Plane
    # The serving model and the width the table's index is declared for.
    model: str
    width: int
    # Milliseconds since the newest beat of a process below the migration, and whether
    # one of them is live.
    below_age_ms: int
    below_live: bool
    # The loaded bytes of every index that is ready, or has been and is catching up,
    # by (index table, org, namespace), as last recorded; the turns keep it current.
    ready_graphs: dict[budget.GraphKey, int] = field(default_factory=dict)
    # The memory budget in bytes; None when it could not be read, which begins no build
    # from nothing and calls none ready.
    limit: int | None = None
    # The builds in flight of the deployment's orgs that take work.
    flights: budget.Flights = field(default_factory=budget.Flights)
    started: float = field(default_factory=lambda: time.monotonic())

    @property
    def room(self) -> budget.Room | None:
        """The memory budget over `ready_graphs` as the turns left them; None when the
        budget could not be read."""
        return None if self.limit is None else budget.Room(self.limit, self.ready_graphs)

    def spent(self) -> bool:
        """Whether the pass's budget is used up; raises when the pass was stopped."""
        self.plane.hooks.check_stop()
        return time.monotonic() - self.started > PASS_BUDGET_SECONDS


def whole_after_ms() -> int:
    """How long after a method row changes, or a partition is dropped, every write that
    started before it has ended: the state cache period plus a write's time limit. A
    row written inside it can lack its index row."""
    return int((vi.STATE_CACHE_SECONDS + write_limit_s()) * 1000)


def unread_after_ms() -> int:
    """How long after a state row stops vouching for an index every search that read
    the state before it has ended (`vi.SEARCH_HOLD_SECONDS`). A partition dropped
    sooner is read, empty or half filled, by a search that still trusts the index."""
    return int(vi.SEARCH_HOLD_SECONDS * 1000)


async def graph_bytes_by_namespace(
    plane: Plane, org: str, namespaces: Collection[str] | None
) -> dict[str, int]:
    """The loaded graph bytes of each of the org's namespaces' index on `plane` that a
    search may load (`budget.loads_graph`), as its build row records them as the
    namespace's own (`IndexState.loaded_bytes`, the rule the status reads); `namespaces`
    None: every indexed namespace of the org. One read of the org's build states; with
    the budget at 0 no index holds a graph. A graph still building counts nothing, and so
    does a row that records no figure of its own until this release's pass verifies it:
    the release before this one recorded serialized bytes, and in a row it failed for the
    index cache the sum of every graph of the deployment, every org's."""
    if budget.switched_off():
        return {}
    keep = None if namespaces is None else set(namespaces)
    graphs: dict[str, int] = {}
    for s in await index_state.org_build_states(plane.spec, org):
        loaded = s.loaded_bytes() if budget.loads_graph(s) else None
        if loaded is not None and (keep is None or s.namespace in keep):
            graphs[s.namespace] = loaded
    return graphs


async def read_pass(plane: Plane, states: Sequence[IndexState], refused: list[str] | None) -> Pass:
    """The pass's own reads: the fleet, the serving model, the declared width, the
    graphs and the builds in flight of every index of the deployment, and the memory
    budget. `refused` is the orgs that take no work (`org_registry.work_refused`): their
    builds hold no slot. Raises when one but the budget cannot be read, so the pass
    writes no stamp; an unread budget is noted and leaves `limit` None."""
    spec = plane.spec
    below_age_ms, below_live = await instances.read_below(get_client(), spec.migration)
    graphs, every = budget.ready_graphs(spec, states), list(states)
    for other in plane.indexes:
        if other != spec:
            with own_write_reads():
                others = await index_state.build_states(other)
            graphs |= budget.ready_graphs(other, others)
            every += others
    limit: int | None
    try:
        limit = await budget.limit_bytes()
    except Exception as e:  # noqa: BLE001 — an unread budget holds the builds, never the stamps of ready indexes
        plane.hooks.note_failure(e, "vector index budget")
        limit = None
    return Pass(
        plane=plane,
        model=plane.hooks.model(),
        width=await index_state.declared_width(spec),
        below_age_ms=below_age_ms,
        below_live=below_live,
        ready_graphs=graphs,
        limit=limit,
        flights=budget.flights(s for s in every if org_registry.takes_work(s.org, refused)),
    )


def _record_parts(d: dict[str, Any], parts: dict[str, Any], width: int) -> None:
    """The parts' counts into a `build` row's detail: the rows, the rescoring estimate,
    the rows of each partition where the store counts them, and the graphs' loaded
    bytes. Those are the allocator's block model of the parts, unless the detail holds
    an observed figure for the same part sizes: a measurement is kept until merges
    change the parts."""
    d.update(rows=parts["n"], estimate=parts["estimate"])
    if "partition_rows" in parts:
        d["partition_rows"] = parts["partition_rows"]
    part_rows = sorted(parts["part_rows"])
    if d.get(vi.LOADED_BY) == budget.OBSERVED and d.get(_OBSERVED_PARTS) == part_rows:
        return
    d.pop(_OBSERVED_PARTS, None)
    d.update(
        {
            vi.GRAPH_BYTES: budget.graph_model_bytes(part_rows, width),
            vi.LOADED_BY: budget.BLOCK_CAPACITY,
        }
    )


def _count_build(spec: IndexSpec, reason: str) -> None:
    """One `loom.vector_index.builds` count: an index began again, and why. Never
    raises."""
    global _BUILDS
    try:
        from opentelemetry import metrics as _metrics

        if _BUILDS is None:
            _BUILDS = _metrics.get_meter("loom.vector_index").create_counter(
                name="loom.vector_index.builds",
                description="Vector index builds begun again from an empty partition, by "
                "index table and reason",
                unit="1",
            )
        _BUILDS.add(1, attributes={"index": spec.index_name, "reason": reason[:32]})
    except Exception:  # noqa: BLE001 — telemetry must never fail a build
        pass


_BUILDS: Any = None

# The builds this process wrote as failed since it started, by index table and reason;
# `loom.vector_index.failed_builds_total` exports them. The gauge is read on the metric
# reader's thread.
_FAILED: Counter[tuple[str, str]] = Counter()
_FAILED_LOCK = threading.Lock()
_FAIL_REASONS = (vi.RECALL_CHECK_FAILED,)


def failed_builds() -> dict[tuple[str, str], int]:
    """The builds this process wrote as failed, by (index table, reason): each reason
    of an index whose worker ran a pass here, from 0."""
    with _FAILED_LOCK:
        return dict(_FAILED)


def _seed_reasons(spec: IndexSpec) -> None:
    """Export a 0 for each reason before the first failure, so a rule that reads the
    increase sees that failure too."""
    with _FAILED_LOCK:
        for reason in _FAIL_REASONS:
            _FAILED.setdefault((spec.index_name, reason), 0)


async def _drop(plane: Plane, org: str, namespace: str) -> None:
    """Drop the namespace's partitions, unless the pass was stopped: another process
    may be filling them by now."""
    plane.hooks.check_stop()
    await plane.hooks.drop(org, namespace)


class _Turn:
    """One namespace's turn: the `detail` it is changing and the times ClickHouse is to
    stamp into it with the next write."""

    def __init__(self, state: IndexState, env: Pass) -> None:
        self.state, self.env = state, env
        self.plane = env.plane
        # The times stay in the row: the statement that writes it carries them over.
        self.detail: dict[str, Any] = {k: v for k, v in state.detail.items() if k not in _TIMES}
        self.stamps: list[str] = []
        self.keep: tuple[str, ...] = _TIMES
        # The build began in this turn: the ages the state read holds are another's.
        self.fresh = False

    @property
    def scope(self) -> tuple[str, str]:
        return self.state.org, self.state.namespace

    @property
    def graph(self) -> tuple[str, str, str]:
        """The turn's index in the pass's `ready_graphs`."""
        return (self.plane.spec.index_table, *self.scope)

    @property
    def was_ready(self) -> bool:
        """Whether the build the turn found has been ready."""
        return not self.fresh and vi.READY_AT in self.state.ages_ms

    async def write(self, value: str, *stamp: str) -> str:
        """Write the `build` row; `value` back, as the turn's outcome. A stopped pass
        writes none: the row it read may be older than the one another process wrote."""
        self.plane.hooks.check_stop()
        if value != vi.READY and not self.was_ready:
            # An index that is being built again, or failed, has no graph a search
            # reads: it takes no room in the cache from the turns that follow in this
            # pass. One that has been ready and is catching up keeps its room.
            self.env.ready_graphs.pop(self.graph, None)
        await index_state.write_build(
            self.plane.spec,
            *self.scope,
            value,
            detail=json.dumps(self.detail, sort_keys=True),
            keep=self.keep,
            stamp=[*self.stamps, *stamp],
            actor=self.plane.spec.actor,
        )
        self.stamps, self.keep = [], _TIMES
        return value

    async def begin(self, reason: str) -> str:
        """Start the build again from an empty partition: write `building`, and leave
        the drop to a later turn. A search that read the row this one replaces may
        still read the index, so the drop waits `unread_after_ms()` from this write.
        Of the held row's times only the last fill start is kept: the drop waits it
        out too. `reason` is counted (`_count_build`)."""
        self.detail = {
            "reset": self.state.reset,
            "model": self.env.model,
            "width": self.env.width,
            "phase": vi.PHASE_DROP,
        }
        self.keep, self.fresh = (vi.FILL_STARTED_AT,), True
        written = await self.write(vi.BUILDING, vi.STARTED_AT)
        _count_build(self.plane.spec, reason)
        return written

    def restart_walk(self) -> None:
        """Send the walk back to the first row, with nothing counted, and record the
        copied count it starts from."""
        self.detail.update({_CURSOR: "", _WALK_FROM: self.copied})
        self.detail.pop(_COUNTED, None)

    @property
    def copied(self) -> int:
        """The rows the walks copied since the build began or the index was last
        audited."""
        return int(self.detail.get(_INSERTED) or 0)

    async def still_asked(self) -> bool:
        """Whether the state, read now, still asks for this build: the method is
        `hnsw` and the newest reset is the one the build names, with no erasure's drop
        to come."""
        with own_write_reads():
            now = await index_state.build_state(self.plane.spec, *self.scope)
        return (
            now.method == vi.HNSW
            and now.reset == self.detail.get("reset")
            and not now.reset_pending
        )


async def advance(state: IndexState, env: Pass) -> str:
    """One turn of a namespace whose method is `hnsw`; what it left the build as, or
    `waiting` when it wrote nothing."""
    if state.reset_pending or env.below_live or not env.width:
        # An erasure's drop is to come, a process that writes no index row is live, or
        # the table declares no index: no build and no stamp.
        return "waiting"
    turn = _Turn(state, env)
    if state.build not in _HOLDS_PARTITIONS or state.detail.get("reset") != state.reset:
        return await _begin(turn, state.reset_reason or vi.RESET_SET)
    if state.build in (vi.FAILED, vi.HELD):
        started_ms = state.ages_ms.get(vi.STARTED_AT)
        if _purge_due(state) and (started_ms is None or started_ms >= vi.AUDIT_SECONDS * 1000):
            # A failed or held index is never audited, but writers still copy rows into
            # it: a purge request is answered within an audit period, as a ready one's is.
            return await _begin(turn, vi.BEGAN_PURGE)
        if not state.held():
            # The index failed its own check: a reset builds it again.
            return vi.FAILED
        if state.failed_for_cache():
            # Its graphs' figure sums every graph of the deployment: the checks count
            # the parts' model again.
            for key in ("reason", "cache_bytes", vi.GRAPH_BYTES):
                turn.detail.pop(key, None)
    ready = state.build == vi.READY
    begun_ms = state.build_age_ms if ready else state.ages_ms.get(vi.STARTED_AT, 0)
    if not state.names(model=env.model, width=env.width) or env.below_age_ms < begun_ms:
        # Another model or width serves, or a process below the migration beat since:
        # it may have written rows with no index row and erased without the drop.
        return await _begin(turn, vi.BEGAN_STALE)
    if ready and state.fresh():
        return await _verify(turn)
    if ready:
        # Nobody vouched for the index for ten minutes: catch up before anything else.
        turn.detail["phase"] = vi.PHASE_CATCH_UP
        turn.restart_walk()
    return await _build(turn)


def _log_waiting(turn: _Turn, value: str, limit: str) -> None:
    log.info(
        "vector index build %s/%s %s: %s",
        log_value(turn.state.org),
        log_value(turn.state.namespace),
        value,
        limit,
    )


async def _begin(turn: _Turn, reason: str) -> str:
    """Begin the build (`_Turn.begin`). A build with no partitions to drop (no row,
    `off` or `queued`) takes a free slot, and without one waits `queued`; with the
    budget unread it waits and writes nothing. Any other begins at once, past the
    bound in flight: a `building` row holds its slot already, and the partitions of a
    held, failed or ready index hold copies that writers made. Its drop answers a
    purge, an erasure or a stale or worn index, and is never kept waiting."""
    env, state = turn.env, turn.state
    if state.build not in _HOLDS_PARTITIONS:
        if env.limit is None:
            return vi.QUEUED if state.build == vi.QUEUED else "waiting"
        wait = env.flights.wait(state.org)
        if wait:
            return await _queue(turn, wait)
        env.flights.take(state.org)
    return await turn.begin(reason)


async def _queue(turn: _Turn, limit: str) -> str:
    """Write the build `queued` behind `limit`, the setting whose slots are taken, with
    nothing a writer copies rows for; nothing when the row already says so. A row
    queued before keeps its time: the oldest begins first."""
    state = turn.state
    queued = state.build == vi.QUEUED
    if queued and state.detail.get(vi.LIMIT) == limit:
        return vi.QUEUED
    turn.detail = {vi.LIMIT: limit}
    if queued:
        turn.keep = (vi.FILL_STARTED_AT, vi.QUEUED_AT)
        return await turn.write(vi.QUEUED)
    _log_waiting(turn, vi.QUEUED, limit)
    turn.keep = (vi.FILL_STARTED_AT,)
    return await turn.write(vi.QUEUED, vi.QUEUED_AT)


async def _hold(turn: _Turn, limit: str) -> str:
    """Hold the build behind `limit`, the setting its graphs would pass or, once they
    fit, the one whose slots are taken: nothing is dropped, writers keep copying into
    its partitions, searches keep their scan, and each pass takes the checks again.
    Nothing is written when the row already names `limit` and the graphs' figure: an
    observed figure, or a model changed by merges, is always written."""
    state = turn.state
    turn.detail.update({"reason": vi.REASON_BUDGET, vi.LIMIT: limit})
    if state.build == vi.HELD and all(
        state.detail.get(key) == turn.detail.get(key) for key in _HELD_KEYS
    ):
        return vi.HELD
    if not state.held():
        _log_waiting(turn, vi.HELD, limit)
    return await turn.write(vi.HELD)


async def _walk(turn: _Turn, value: str, *, count: bool = False) -> bool | None:
    """Copy the rows the index lacks, in batches along the store's cursor from the
    cursor in the turn's detail. True when the walk reached the end, False when the
    pass's budget ran out first, None when the state stopped asking for this build. A
    batch that lacks nothing issues no insert. Before each fill statement the state is
    read again and the row is written with the cursor and the fill start; what the
    statement copies is added to the detail's count. One statement copies at most a
    batch of rows, so a batch that lacks more, because one cursor value holds more rows
    than a batch, is walked again before the cursor moves. With `count` the walk also
    counts the index rows of each batch it passes, and of every cursor value after the
    last that holds a source row, into the detail's sums."""
    env, d = turn.env, turn.detail
    store = turn.plane.store
    org, namespace = turn.scope
    while not env.spent():
        batch = turn.plane.batch_rows
        after = str(d.get(_CURSOR) or "")
        upto, last = await store.batch_end(org, namespace, model=env.model, after=after, rows=batch)
        if upto:
            lacking = await store.missing(
                org, namespace, model=env.model, dim=env.width, after=after, upto=upto
            )
            if lacking:
                if not await turn.still_asked():
                    return None
                await turn.write(value, vi.FILL_STARTED_AT)
                await store.fill(
                    org,
                    namespace,
                    model=env.model,
                    dim=env.width,
                    after=after,
                    upto=upto,
                    rows=batch,
                )
                d[_INSERTED] = turn.copied + min(lacking, batch)
                if lacking > batch:
                    continue
        if count:
            seen = await store.counts(
                org, namespace, model=env.model, after=after, upto=None if last else upto
            )
            held = d.setdefault(_COUNTED, dict.fromkeys(vi.COUNT_NAMES, 0))
            for name in vi.COUNT_NAMES:
                held[name] += seen[name]
        if upto:
            d[_CURSOR] = upto
        if last:
            return True
    return False


async def _build(turn: _Turn) -> str:
    """Take a `building` build as far as this pass can; what it left the build as."""
    d, state = turn.detail, turn.state
    org, namespace = turn.scope
    dropped_ms = state.ages_ms.get(vi.DROPPED_AT)
    if d.get("phase") == vi.PHASE_DROP:
        if state.ages_ms.get(vi.STARTED_AT, 0) < unread_after_ms():
            return "waiting"  # a search may still read the index under the state it holds
        if await index_state.fill_wait_seconds(turn.plane.spec, org, [namespace]) > 0:
            return "waiting"  # a fill statement that read a row may still commit
        await _drop(turn.plane, org, namespace)
        d.update({"phase": vi.PHASE_FILL, _CURSOR: ""})
        turn.stamps.append(vi.DROPPED_AT)
        dropped_ms = 0
    if d.get("phase") == vi.PHASE_FILL:
        done = await _walk(turn, vi.BUILDING)
        if done is None:
            return "waiting"
        if not done:
            return await turn.write(vi.BUILDING)
        d["phase"] = vi.PHASE_CATCH_UP
        turn.restart_walk()
    if d.get("phase") == vi.PHASE_CATCH_UP:
        if min(state.method_age_ms, dropped_ms or 0) < whole_after_ms():
            return await turn.write(vi.BUILDING)  # a write may still skip its index row
        done = await _walk(turn, vi.BUILDING, count=True)
        if done is None:
            return "waiting"
        if done and turn.copied != d.get(_WALK_FROM):
            # A walk whose count of copied rows moved, in this pass or in the row it
            # resumed from, is walked again; so is one whose row holds no start count.
            # A fill's rows reach the row with its next write: a pass that ended
            # before that write left them uncounted.
            turn.restart_walk()
            done = False
        if not done:
            return await turn.write(vi.BUILDING)
        if turn.was_ready:
            # The index was checked when it was first ready, and nothing the time
            # without a stamp can change is the checks': the walk copied what was
            # missing, and the counts say whether it is worn.
            await _look(turn)
            return await _audited(turn)
        d.update({"phase": vi.PHASE_SETTLE, _CURSOR: ""})
    return await _settle(turn)


def _counted(d: dict[str, Any]) -> dict[str, int]:
    """The sums of the last walk's counts."""
    held = d.get(_COUNTED) or {}
    return {name: int(held.get(name) or 0) for name in vi.COUNT_NAMES}


async def _settle(turn: _Turn) -> str:
    """Wait for ClickHouse's merges to build the graphs, then check the index: its keys,
    its graphs' loaded bytes within the memory budget and the org's share, its recall.
    Call it ready, held, failed, or one to build again. A held build holds no slot: one
    that still waits for merges, or meets a spent pass or an unread budget, stays held
    unwritten; one that fits with no slot free stays held behind the setting whose
    slots are taken; and one that fits, its observed growth too, takes a slot for the
    recall check, which a cut leaves `building`."""
    env, d = turn.env, turn.detail
    org, namespace = turn.scope
    held = turn.state.held()
    parts = await turn.plane.store.parts(org, namespace, model=env.model)
    _record_parts(d, parts, env.width)
    room = env.room
    if parts["estimate"] >= vi.RESCORING_BOUND_ROWS or env.spent() or room is None:
        return vi.HELD if held else await turn.write(vi.BUILDING)
    counts = _counted(d)
    if turn.plane.worn(counts, turn.state):
        return await _begin(turn, vi.BEGAN_WORN)
    if refused := room.refusal(org, turn.graph, d[vi.GRAPH_BYTES]):
        return await _hold(turn, refused)
    if held and (wait := env.flights.wait(org)):
        return await _hold(turn, wait)
    if d.get(vi.LOADED_BY) != budget.OBSERVED:
        # Before the recall check's first read, which loads the graphs: the cache's
        # growth is the graphs' only while nothing loaded them yet.
        seen = await budget.observe(
            lambda: _load_probe(turn), d[vi.GRAPH_BYTES], index=turn.plane.spec.index_name
        )
        if seen is not None:
            d.update({vi.GRAPH_BYTES: seen, vi.LOADED_BY: budget.OBSERVED})
            d[_OBSERVED_PARTS] = sorted(parts["part_rows"])
            if refused := room.refusal(org, turn.graph, seen):
                return await _hold(turn, refused)
    if held:
        env.flights.take(org)
    for key in (vi.LIMIT, "reason"):
        d.pop(key, None)  # a held build that fits again
    checked = await _recall(turn)
    if checked is None:
        return await turn.write(vi.BUILDING)  # the next pass goes on with the check
    d["checked_recall"] = checked
    if checked < vi.RECALL_FLOOR:
        return await _fail(turn, vi.RECALL_CHECK_FAILED)
    d.update(missing=0, dead=counts["dead"])
    for key in _PROGRESS_KEYS:
        d.pop(key, None)
    env.ready_graphs[turn.graph] = d[vi.GRAPH_BYTES]
    return await turn.write(vi.READY, vi.AUDITED_AT, vi.READY_AT)


async def _load_probe(turn: _Turn) -> str:
    """Load the namespace's graphs through one candidate read with a stored vector; the
    replica that answered it, '' for an index that holds no vector."""
    env, store = turn.env, turn.plane.store
    org, namespace = turn.scope
    for own in await store.sample(org, namespace, model=env.model, vectors=1):
        return await store.load_probe(
            org,
            namespace,
            model=env.model,
            of=own,
            count=vi.CANDIDATE_COUNT,
            candidate_list=vi.SEARCH_CANDIDATE_LIST,
            seconds=vi.VERIFY_READ_SECONDS,
        )
    return ""


async def _fail(turn: _Turn, reason: str) -> str:
    """Write the build as failed for `reason`, and count it (`failed_builds`)."""
    turn.detail["reason"] = reason
    written = await turn.write(vi.FAILED)
    with _FAILED_LOCK:
        _FAILED[(turn.plane.spec.index_name, reason)] += 1
    return written


async def _sample(turn: _Turn) -> tuple[list[Key], int, int]:
    """The sampled keys a recall check has still to search, and what the ones it
    searched found. A check that a pass's budget cut kept them in the detail, and goes
    on with them while the index holds every one. Otherwise the check starts: a new
    sample, with nothing found yet."""
    env, store = turn.env, turn.plane.store
    org, namespace = turn.scope
    left, hits, wanted = vi.kept_sample(turn.detail.pop(_RECALL, None), turn.plane.parse_key)
    # The sample is a row per index row and the read counts a key once: a key the
    # index holds twice is twice among the kept keys.
    if left and await store.held_keys(org, namespace, model=env.model, keys=left) == len(set(left)):
        return left, hits, wanted
    sampled = await store.sample(org, namespace, model=env.model, vectors=vi.RECALL_SAMPLE_VECTORS)
    return sampled, 0, 0


async def _recall(turn: _Turn) -> float | None:
    """Recall@10 of the index on the namespace's own vectors: each sampled vector's
    nearest keys among its candidates against the exact scan of the source table, the
    vector's own row left out of both. A search takes spare keys beyond its page,
    which the rows whose source row is gone use up, so an exact neighbour is found when
    it is among them. Rows at one distance tie, so a kept key as near as the farthest
    exact neighbour counts as one found (`vi.neighbours_found`). A check scores one
    sample, drawn when it starts, and gives a value only once every key of it was
    searched. None when the pass's budget ran out between two vectors: the detail
    holds the keys still to search and what the others found, and the next pass goes
    on with those keys."""
    env, d, store = turn.env, turn.detail, turn.plane.store
    org, namespace = turn.scope
    left, hits, wanted = await _sample(turn)
    for done, own in enumerate(left):
        if done and env.spent():
            d[_RECALL] = {"left": left[done:], "hits": hits, "wanted": wanted}
            return None
        found = await store.nearest_keys(
            org,
            namespace,
            model=env.model,
            of=own,
            count=vi.CANDIDATE_COUNT,
            candidate_list=vi.SEARCH_CANDIDATE_LIST,
            seconds=vi.VERIFY_READ_SECONDS,
            keys=vi.RECALL_NEIGHBOURS + turn.plane.spare_keys,
        )
        exact = await store.exact_neighbours(
            org, namespace, model=env.model, dim=env.width, of=own, count=vi.RECALL_NEIGHBOURS
        )
        got, of = vi.neighbours_found(found, exact)
        hits, wanted = hits + got, wanted + of
    return vi.recall(hits, wanted)


async def _look(turn: _Turn) -> None:
    """Read a ready index's parts into the detail and its graphs' loaded bytes into the
    pass's count, whether or not they still fit the memory budget (it keeps serving:
    only new builds are held), and run one candidate read with a stored vector, which
    keeps the graph loaded on the replica it reaches."""
    env, d, store = turn.env, turn.detail, turn.plane.store
    org, namespace = turn.scope
    parts = await store.parts(org, namespace, model=env.model)
    _record_parts(d, parts, env.width)
    env.ready_graphs[turn.graph] = d[vi.GRAPH_BYTES]
    for own in await store.sample(org, namespace, model=env.model, vectors=1):
        await store.candidates_of_stored(
            org,
            namespace,
            model=env.model,
            of=own,
            count=vi.CANDIDATE_COUNT,
            candidate_list=vi.SEARCH_CANDIDATE_LIST,
            seconds=vi.VERIFY_READ_SECONDS,
        )


async def _audited(turn: _Turn) -> str:
    """End a walk that reached the last row of an index that has been ready: build it
    again when the walk's counts say it is worn, else write `ready` with what the walk
    copied and the dead rows it counted."""
    d = turn.detail
    counts = _counted(d)
    if turn.plane.worn(counts, turn.state):
        return await _begin(turn, vi.BEGAN_WORN)
    d.update(missing=turn.copied, dead=counts["dead"])
    for key in _PROGRESS_KEYS:
        d.pop(key, None)
    return await turn.write(vi.READY, vi.AUDITED_AT)


def _purge_due(state: IndexState) -> bool:
    """A purge request newer than the build's start, or a windowed one whose window has
    closed: the index may hold copies of vectors whose source rows were deleted."""
    return state.purged_since_start() or state.purge_due_since_start()


async def _verify(turn: _Turn) -> str:
    """Vouch for a ready index again: read its parts, run one candidate read with a
    stored vector, audit it when an hour has passed, and write the row. That write is
    the stamp a search checks. An audit that finds a purge request newer than the
    build's start, or a windowed one whose window closed, begins the build again, which
    answers every request before its own start, so a namespace rebuilds for purges at
    most once an audit period. The start and not the drop: a write may copy a vector
    between the drop and its stamp."""
    d = turn.detail
    audited_ms = turn.state.ages_ms.get(vi.AUDITED_AT)
    due = _CURSOR in d or audited_ms is None or audited_ms >= vi.AUDIT_SECONDS * 1000
    if due and _purge_due(turn.state):
        return await _begin(turn, vi.BEGAN_PURGE)
    await _look(turn)
    if due:
        done = await _walk(turn, vi.READY, count=True)
        if done is None:
            return "waiting"
        if done:
            return await _audited(turn)
    return await turn.write(vi.READY)


async def _off(plane: Plane, state: IndexState, since_ms: int) -> str:
    """Drop the namespace's partitions and write `off`, once the row that took the
    index from its searches is `since_ms` old, long enough for every writer and every
    search to have read it, and no fill statement can still commit."""
    if since_ms < max(whole_after_ms(), unread_after_ms()):
        return "waiting"
    if await index_state.fill_wait_seconds(plane.spec, state.org, [state.namespace]) > 0:
        return "waiting"
    await _drop(plane, state.org, state.namespace)
    await index_state.write_build(
        plane.spec, state.org, state.namespace, vi.OFF, detail="{}", actor=plane.spec.actor
    )
    return vi.OFF


async def turn_off(plane: Plane, state: IndexState) -> str:
    """Drop the partitions of a namespace whose method is `brute_force` and write
    `off`, once every writer and every search has read the method and no fill
    statement can still commit."""
    return await _off(plane, state, state.method_age_ms)


async def disable(plane: Plane, state: IndexState) -> str:
    """One turn of a namespace whose method is `hnsw` while the index is turned off
    for the deployment: drop its partitions and write `off`. A search whose process
    has not read the setting yet may still read the index, so the turn first writes a
    `building` row, which vouches for nothing, and drops in a later turn, once every
    search and every write that began before that row has ended and no fill statement
    can still commit. A build that was waiting to drop is at that row already."""
    if state.build != vi.BUILDING or state.detail.get("phase") != vi.PHASE_DROP:
        plane.hooks.check_stop()
        await index_state.write_build(
            plane.spec,
            state.org,
            state.namespace,
            vi.BUILDING,
            detail=json.dumps({"phase": vi.PHASE_DROP}),
            keep=(vi.FILL_STARTED_AT,),
            stamp=[vi.STARTED_AT],
            actor=plane.spec.actor,
        )
        return vi.BUILDING
    return await _off(plane, state, state.ages_ms.get(vi.STARTED_AT, 0))


async def sweep(plane: Plane, states: Sequence[IndexState], *, disabled: bool = False) -> int:
    """Drop the partitions of every namespace that holds index rows and no `method`
    row, and delete a `build` row that has none beside it: what an erasure of the
    namespace's state left behind a build. With the index turned off for the
    deployment, drop again the partitions of every namespace the build turned off: a
    process that had not read the setting may have written index rows since. How many
    namespaces it cleared."""
    swept = 0
    for org, namespace in await plane.store.orphans():
        await _drop(plane, org, namespace)
        swept += 1
    for state in states:
        if state.build and not state.method:
            plane.hooks.check_stop()
            await plane.hooks.delete_build_row(state.org, state.namespace)
            swept += 1
        elif disabled and state.method == vi.HNSW and state.build == vi.OFF:
            await _drop(plane, state.org, state.namespace)
    return swept


def _sweep_due(plane: Plane) -> bool:
    """Whether an hour has passed since the sweep the worker's cursor names. The
    cursor is the pass row's, so another process reads it; the hour is this process's
    clock, which only paces a drop that is safe at any time."""
    try:
        return time.time() - float(plane.hooks.resume_cursor() or 0) >= vi.AUDIT_SECONDS
    except ValueError:
        return True


def _turn_order(state: IndexState) -> tuple[int, int]:
    """Where a namespace's turn comes in a pass: the indexes a search trusts first, then
    the indexes catching up and the builds under way, the held builds, the queued ones
    oldest first, and the rest. A build's or a stale index's walk may use the pass's
    budget, a search stops trusting an index whose stamp is ten minutes old, and the
    oldest queued build takes the first free slot."""
    if state.build == vi.READY and state.fresh():
        return (0, 0)
    if state.build in (vi.READY, vi.BUILDING):
        return (1, 0)
    if state.held():
        return (2, 0)
    if state.build == vi.QUEUED:
        return (3, -state.ages_ms.get(vi.QUEUED_AT, 0))
    return (4, 0)


def _record_levels(plane: Plane, env: Pass | None, outcome: Counter[str], off: bool) -> None:
    """What the pass read of the memory budget and the waiting builds, for the gauges. A
    pass with no namespace to build (`env` None) read neither the budget nor the graphs,
    unless every index is off: the budget is then 0, and so is what the graphs take."""
    graphs = env.ready_graphs if env is not None else {}
    limit: int | None = None
    used: int | None = None
    if off:
        limit = used = 0
    elif env is not None:
        limit, used = env.limit, sum(graphs.values())
    budget.record_levels(
        plane.spec.index_name,
        budget.Levels(
            limit=limit,
            used=used,
            loaded=sum(v for k, v in graphs.items() if k[0] == plane.spec.index_table),
            queued=outcome[vi.QUEUED],
            held=outcome[vi.HELD],
        ),
    )


async def run_once(plane: Plane) -> dict[str, int]:
    """One pass over every namespace that holds a state row. With no namespace whose
    method is `hnsw`, and none turned off since its last build, it is the state read
    alone, and hourly the read of the index table's partitions. With every index turned
    off for the deployment no index is built or verified, and every namespace whose
    method is `hnsw` is turned off as one set to `brute_force` is."""
    _seed_reasons(plane.spec)
    with own_write_reads():
        states = await index_state.build_states(plane.spec)
    outcome: Counter[str] = Counter()
    disabled = budget.switched_off()
    # An org that is not active on this cell gets no build or stamp; turning an index off
    # below only drops it.
    refused = await org_registry.work_refused()
    indexed = [
        s
        for s in states
        if s.method == vi.HNSW and not disabled and org_registry.takes_work(s.org, refused)
    ]
    env: Pass | None = None
    if indexed:
        env = await read_pass(plane, states, refused)
        for state in sorted(indexed, key=_turn_order):
            try:
                outcome[await advance(state, env)] += 1
            except Exception as e:  # noqa: BLE001 — one namespace's failure must not cost the others their stamp
                plane.hooks.note_failure(e, "vector index build")
                log.warning(
                    "vector index build: %s/%s stays as it is: %s",
                    log_value(state.org),
                    log_value(state.namespace),
                    error_summary(e),
                )
                outcome["errors"] += 1
    for state in states:
        if state.method == vi.BRUTE_FORCE and state.build != vi.OFF:
            outcome[await turn_off(plane, state)] += 1
        elif disabled and state.method == vi.HNSW and state.build != vi.OFF:
            outcome[await disable(plane, state)] += 1
    if _sweep_due(plane):
        outcome["swept"] += await sweep(plane, states, disabled=disabled)
        plane.hooks.set_cursor(str(int(time.time())))
    _record_levels(plane, env, outcome, disabled)
    return dict(outcome)
