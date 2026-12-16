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

- none, `off`, or one that names another reset, model or width: begin. The build
  writes `building`, waits in later turns until no search still reads the index
  under the state it held and no earlier fill statement can still commit, drops
  the namespace's partitions, copies its live rows in batches along the store's
  cursor, walks them again once every writer writes index rows, until a walk copies
  nothing, waits for the graphs, then checks: every key once, the graphs inside
  ClickHouse's index cache, recall against the exact scan.
- `ready`: verify. A process below the migration that beat since the stamp starts
  the build again once it is gone. A stamp older than ten minutes goes back to the
  catch-up walk before the row says `ready` again. Otherwise the pass reads the
  parts, runs one candidate read, which keeps the graph loaded, and writes the row
  again. Hourly it also audits: a purge request newer than the build's start, or a
  windowed one whose `due_at` has passed, begins the build again, rows the index lacks
  are copied and counted, and dead rows past the plane's bound start the build again.
- `failed`: for the recall check, nothing, until a newer reset. For the cache, the
  build takes its checks again in a pass that has budget for them: the room other
  indexes take can come back. Either way a purge request newer than the build's
  start, or a windowed one whose `due_at` has passed, begins the build again once the
  build is an audit period old.

A reset whose partition drop is still to come belongs to an erasure: the build waits
for the erasure's second reset.

With the index turned off for the deployment (`state.disabled`) no namespace takes one
of those turns. Each whose method is `hnsw` is taken to `off` instead (`disable`): a
`building` row first, then the partition drop once no search and no write that began
before that row can still run. Turned on again, the build begins from `off`.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from server.core import instances, org_registry
from server.core.ch import get_client, own_write_reads, write_limit_s
from server.core.error_summary import error_summary
from server.core.logging_config import log_value
from server.core.repo_base import _CHClient, _default_client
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
# What a build in progress keeps in the `detail` and a `ready` row does not hold.
_PROGRESS_KEYS = ("phase", _CURSOR, _INSERTED, _COUNTED, _WALK_FROM)
# The times of a `build` row's `detail`, each written by ClickHouse from its own clock.
_TIMES = (vi.FILL_STARTED_AT, *vi.BUILD_TIMES)

INDEX_CACHE = (
    "SELECT toUInt64OrZero(value) AS bytes FROM system.server_settings "
    "WHERE name = 'vector_similarity_index_cache_size'"
)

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
    # the cache check sums them all.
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
    # The graph bytes of every index that is ready, or has been and is catching up,
    # by (index table, org, namespace), as last recorded.
    ready_graphs: dict[tuple[str, str, str], int] = field(default_factory=dict)
    started: float = field(default_factory=lambda: time.monotonic())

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


def _ready_graphs(spec: IndexSpec, states: Sequence[IndexState]) -> dict[tuple[str, str, str], int]:
    """The graph bytes of the spec's indexes that are ready, or have been and are
    catching up. An index that has been ready keeps its graph while it catches up, and
    says `ready` again with no cache check. A build begun again drops the time."""
    return {
        (spec.index_table, s.org, s.namespace): int(s.detail.get("graph_bytes") or 0)
        for s in states
        if s.method == vi.HNSW and (s.build == vi.READY or vi.READY_AT in s.ages_ms)
    }


async def read_pass(plane: Plane, states: Sequence[IndexState]) -> Pass:
    """The pass's own reads: the fleet, the serving model, the declared width, and the
    graphs of every other index of the deployment that is turned on. Raises when one
    cannot be read, so the pass writes no stamp."""
    spec = plane.spec
    below_age_ms, below_live = await instances.read_below(get_client(), spec.migration)
    graphs = _ready_graphs(spec, states)
    for other in plane.indexes:
        if other != spec and not index_state.disabled(other):
            with own_write_reads():
                graphs |= _ready_graphs(other, await index_state.build_states(other))
    return Pass(
        plane=plane,
        model=plane.hooks.model(),
        width=await index_state.declared_width(spec),
        below_age_ms=below_age_ms,
        below_live=below_live,
        ready_graphs=graphs,
    )


async def index_cache_bytes(*, ch: _CHClient | None = None) -> int:
    """ClickHouse's `vector_similarity_index_cache_size`; 0 when it reports none."""
    row = await (ch or _default_client()).query_one(INDEX_CACHE)
    return int((row or {}).get("bytes") or 0)


def _record_parts(d: dict[str, Any], parts: dict[str, Any]) -> None:
    """The parts' counts into a `build` row's detail: the rows, the rescoring estimate,
    the graph bytes, and the rows of each partition where the store counts them."""
    d.update(rows=parts["n"], estimate=parts["estimate"], graph_bytes=parts["graph_bytes"])
    if "partition_rows" in parts:
        d["partition_rows"] = parts["partition_rows"]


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
_FAIL_REASONS = (vi.CACHE_TOO_SMALL, vi.RECALL_CHECK_FAILED)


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
    if state.build not in (vi.BUILDING, vi.READY, vi.FAILED) or (
        state.detail.get("reset") != state.reset
    ):
        return await turn.begin(state.reset_reason or vi.RESET_SET)
    if state.build == vi.FAILED:
        started_ms = state.ages_ms.get(vi.STARTED_AT)
        if _purge_due(state) and (started_ms is None or started_ms >= vi.AUDIT_SECONDS * 1000):
            # A failed index is never audited, but writers still copy rows into it:
            # a purge request is answered within an audit period, as a ready one's is.
            return await turn.begin(vi.BEGAN_PURGE)
        if state.detail.get("reason") != vi.CACHE_TOO_SMALL or env.spent():
            # The index failed its own check and a reset builds it again, or the pass
            # has no budget for the cache check: the row stays as it is.
            return vi.FAILED
        # The cache is every index's: the room may be back, with no reset of this one.
        for key in ("reason", "cache_bytes"):
            turn.detail.pop(key, None)
    ready = state.build == vi.READY
    begun_ms = state.build_age_ms if ready else state.ages_ms.get(vi.STARTED_AT, 0)
    if not state.names(model=env.model, width=env.width) or env.below_age_ms < begun_ms:
        # Another model or width serves, or a process below the migration beat since:
        # it may have written rows with no index row and erased without the drop.
        return await turn.begin(vi.BEGAN_STALE)
    if ready and state.fresh():
        return await _verify(turn)
    if ready:
        # Nobody vouched for the index for ten minutes: catch up before anything else.
        turn.detail["phase"] = vi.PHASE_CATCH_UP
        turn.restart_walk()
    return await _build(turn)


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
    """Wait for ClickHouse's merges to build the graphs, then check the index and call
    it ready, failed, or one to build again."""
    env, d = turn.env, turn.detail
    org, namespace = turn.scope
    parts = await turn.plane.store.parts(org, namespace, model=env.model)
    _record_parts(d, parts)
    if parts["estimate"] >= vi.RESCORING_BOUND_ROWS or env.spent():
        return await turn.write(vi.BUILDING)
    counts = _counted(d)
    if turn.plane.worn(counts, turn.state):
        return await turn.begin(vi.BEGAN_WORN)
    graphs = parts["graph_bytes"] + sum(
        size for graph, size in env.ready_graphs.items() if graph != turn.graph
    )
    cache = await index_cache_bytes()
    if graphs > vi.INDEX_CACHE_SHARE * cache:
        # A graph larger than the cache is loaded again by every read, silently. The
        # next pass takes the check again: the other graphs or the cache may change.
        d.update(graph_bytes=graphs, cache_bytes=cache)
        return await _fail(turn, vi.CACHE_TOO_SMALL)
    checked = await _recall(turn)
    if checked is None:
        return await turn.write(vi.BUILDING)  # the next pass goes on with the check
    d["checked_recall"] = checked
    if checked < vi.RECALL_FLOOR:
        return await _fail(turn, vi.RECALL_CHECK_FAILED)
    d.update(missing=0, dead=counts["dead"])
    for key in _PROGRESS_KEYS:
        d.pop(key, None)
    env.ready_graphs[turn.graph] = parts["graph_bytes"]
    return await turn.write(vi.READY, vi.AUDITED_AT, vi.READY_AT)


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
    """Read a ready index's parts into the detail and run one candidate read with a
    stored vector, which keeps the graph loaded on the replica it reaches."""
    env, d, store = turn.env, turn.detail, turn.plane.store
    org, namespace = turn.scope
    parts = await store.parts(org, namespace, model=env.model)
    _record_parts(d, parts)
    env.ready_graphs[turn.graph] = parts["graph_bytes"]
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
        return await turn.begin(vi.BEGAN_WORN)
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
        return await turn.begin(vi.BEGAN_PURGE)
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


async def run_once(plane: Plane) -> dict[str, int]:
    """One pass over every namespace that holds a state row. With no namespace whose
    method is `hnsw`, and none turned off since its last build, it is the state read
    alone, and hourly the read of the index table's partitions. With the index turned
    off for the deployment no index is built or verified, and every namespace whose
    method is `hnsw` is turned off as one set to `brute_force` is."""
    _seed_reasons(plane.spec)
    with own_write_reads():
        states = await index_state.build_states(plane.spec)
    outcome: Counter[str] = Counter()
    disabled = index_state.disabled(plane.spec)
    # An org that is not active on this cell gets no build or stamp; turning an index off
    # below only drops it.
    refused = await org_registry.work_refused()
    indexed = [
        s
        for s in states
        if s.method == vi.HNSW and not disabled and org_registry.takes_work(s.org, refused)
    ]
    if indexed:
        env = await read_pass(plane, states)
        # The indexes a search trusts first: a build's or a stale index's walk may use
        # the pass's budget, and a search stops trusting an index whose stamp is ten
        # minutes old.
        for state in sorted(indexed, key=lambda s: not (s.build == vi.READY and s.fresh())):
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
    return dict(outcome)
