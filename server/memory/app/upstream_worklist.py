"""The worklist's `upstream_changed` kind and the count `memory.health` reports: the rows
that rest on a memory that changed after they were written or last confirmed
(`server.memory.domain.upstream`), found by a walk over the namespace's counted edges;
and the counted edges of live memories into one key, which `memory.backlinks` counts.

`evaluate` walks the edges in windows of at most `SCAN_ROWS` edge rows of any relation, in
key order from the namespace's first key: where a window ends, then its counted edges. Of
the upstream keys a window's edges point at, it keeps those whose rows changed state after
the first edge into them (`changed_upstreams`, at most `SCAN_UPSTREAMS` a window, newest
first), and, in a namespace that holds kind rows (`holds_state_rows`, read once a walk),
those whose refuted or set-aside state began after it or before an edge into them was
declared, or ended after it; it judges the rows resting on them `BATCH` keys at a time
with the reads every upstream note makes (`upstream.edge_notes`), inside the reader's
scope on both sides. A decision restored since it was set aside holds no `set-aside:` tag
for the prefilter to find it by, so the `reinstated` notes of rows resting on it show on
reads only. Given an upstream key it reads only the edges into that key. The walk stops
at the namespace's end, at its slice or, counting, at `COUNT_STOP` notes; one that
stopped early, or whose prefilter filled, is `capped`, and its counts are floors. A row
whose history cannot be read whole is neither listed nor counted, and the answer's
`degraded` names it. A namespace with no counted edge answers after one statement
(`any_counted_edge`).

The lister reads with sequential consistency, so a list read after a settle answered shows
it settled on any replica. Its count reads plainly, unless the caller already reads with
sequential consistency (`namespace.worklist`'s `fresh`), whose scope it keeps; the count
`memory.health` reports reads plainly. Nothing is kept: every call reads again. Under the
Postgres authority the prefilter reads ClickHouse's history, so a change the projection
has not delivered yet is found by a read after it lands.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Sequence
from contextlib import AbstractContextManager, nullcontext
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final, Literal, NamedTuple

from server.core.ch import (
    plain_reads,
    sequential_reads,
    sequential_reads_active,
    statement_timeout,
    stops_when_cut,
)
from server.core.ch_errors import TIMEOUT_EXCEEDED_CODE, error_code
from server.core.datetimes import to_naive_utc
from server.core.errors import BackendTimeoutError
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import ReadFilters
from server.memory.app import upstream
from server.memory.domain.memory_types import KIND_TYPES
from server.memory.domain.upstream import Change, Edge, Note, counted, first_declared, keep_args
from server.memory.domain.worklist import UPSTREAM_CHANGED, Caller, Entry
from server.memory.store import operator_edges, upstream_reads
from server.observability import degradations
from server.observability.budgets import request_time_left_s

# not a setting: the edge rows one window spans
SCAN_ROWS: Final = 100_000
# not a setting: the changed upstream keys one window evaluates
SCAN_UPSTREAMS: Final = 2_000
# not a setting: the upstream keys one evaluation round reads
BATCH: Final = 200
# not a setting: the lister's longest slice, inside namespace.worklist's 3 s budget
SLICE_S: Final = 2.5
# not a setting: what the slice leaves of that budget for the kinds read after it
MARGIN_S: Final = 0.3
# not a setting: the notes a count stops at
COUNT_STOP: Final = 1_000
# not a setting: the longest memory.health's count runs, a share of the op's budget
HEALTH_SLICE_S: Final = 0.120
# not a setting: what that count leaves of the op's budget
HEALTH_MARGIN_S: Final = 0.020

Mode = Literal["list", "count"]


class Flagged(NamedTuple):
    """One note: the dependent row, its note on one edge, and, when listed, per edge the
    other writers' live rows at its key with an open note (`RowNotes.others`)."""

    row: upstream.RowRef
    note: Note
    others: dict[tuple[str, str], int]


@dataclass(frozen=True, slots=True)
class Evaluation:
    """What one walk found, and whether it stopped short of the whole namespace."""

    flagged: list[Flagged]
    capped: bool

    @property
    def groups(self) -> int:
        """The upstream keys with an open note."""
        return len({f.note.edge.to_key for f in self.flagged})


def _out_of_time(e: BaseException) -> bool:
    """The walk's slice ended: its own deadline, the client's or ClickHouse's."""
    return isinstance(e, TimeoutError | BackendTimeoutError) or (
        error_code(e) == TIMEOUT_EXCEEDED_CODE
    )


def _reads(mode: Mode) -> AbstractContextManager[None]:
    """A list reads with sequential consistency. A count reads plainly, inside a caller's
    sequential scope as that scope reads: a count asked right after a settle holds it."""
    if mode == "list":
        return sequential_reads()
    return nullcontext() if sequential_reads_active() else plain_reads()


async def evaluate(
    org: str,
    namespace: str,
    *,
    scope: ReadFilters,
    slice_s: float,
    mode: Mode,
    op: str,
    upstream_key: str | None = None,
) -> Evaluation:
    """The notes of the namespace's rows inside `scope`, or of the rows resting on
    `upstream_key`, found within `slice_s` seconds; `op` names the read in `degraded`. A
    read that fails raises."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + slice_s

    def left() -> float:
        if (s := deadline - loop.time()) <= 0:
            raise TimeoutError
        return s

    flagged: list[Flagged] = []
    progress = upstream.Progress()
    capped = False
    try:
        with _reads(mode), stops_when_cut():
            async with asyncio.timeout(slice_s):
                capped = await _walk(
                    org, namespace, scope, mode, upstream_key, left, flagged, progress
                )
    except Exception as e:
        if not _out_of_time(e):
            raise
        capped = True
    if progress.unknown_reason:
        degradations.partial(op, "upstream_unavailable", progress.unknown_reason)
    return Evaluation(flagged, capped)


async def _walk(
    org: str,
    namespace: str,
    scope: ReadFilters,
    mode: Mode,
    upstream_key: str | None,
    left: Callable[[], float],
    flagged: list[Flagged],
    progress: upstream.Progress,
) -> bool:
    """Add the notes of each window to `flagged`, one window after another; whether a
    prefilter filled or the count stopped, so the walk saw less than every note."""
    # A namespace without kind rows has no refuted or set-aside upstream to look for: read
    # beside the first window's edges, so the walk's slice does not wait for it.
    with statement_timeout(left()):
        gate = asyncio.ensure_future(upstream_reads.holds_state_rows(org, namespace, scope=scope))
    try:
        capped = False
        after: str | None = ""
        while after is not None:
            if upstream_key is None:
                with statement_timeout(left()):
                    end = await operator_edges.window_end(
                        org, namespace, after=after, rows=SCAN_ROWS
                    )
                with statement_timeout(left()):
                    edges = await operator_edges.counted_edge_window(
                        org, namespace, after=after, end=end
                    )
            else:
                end = None
                with statement_timeout(left()):
                    edges = [
                        e
                        for e in await operator_edges.edges_into(org, namespace, [upstream_key])
                        if counted(e)
                    ]
            into: dict[str, list[Edge]] = {}
            for e in edges:
                into.setdefault(e.to_key, []).append(e)
            since = {key: min(e.written_at for e in es) for key, es in into.items()}
            # The latest declaration no later write re-affirmed: an edge before which a state
            # run began raises its note whatever its write time.
            declared = {
                key: max(times)
                for key, es in into.items()
                if (times := [d for e in es if (d := first_declared(e)) is not None])
            }
            with statement_timeout(left()):
                changed = await upstream_reads.changed_upstreams(
                    org,
                    namespace,
                    since,
                    scope=scope,
                    limit=SCAN_UPSTREAMS,
                    states=bool(since) and await gate,
                    declared=declared,
                )
            capped |= len(changed) >= SCAN_UPSTREAMS
            keys = [key for key, _ in changed]
            for start in range(0, len(keys), BATCH):
                batch = [e for key in keys[start : start + BATCH] for e in into[key]]
                with statement_timeout(left()):
                    # A count prints no entry, so it does not count other writers' rows.
                    found = await upstream.edge_notes(
                        org, namespace, batch, scope, progress, with_others=mode == "list"
                    )
                flagged += [
                    Flagged(ref, note, dict(notes.others))
                    for ref, notes in found.items()
                    for note in notes.notes
                ]
                if mode == "count" and len(flagged) >= COUNT_STOP:
                    return True
            after = end
        return capped
    finally:
        gate.cancel()
        await asyncio.gather(gate, return_exceptions=True)


def _newest(f: Flagged) -> Change:
    return max(f.note.changes, key=lambda c: c.changed_at)


def _spread(flagged: Sequence[Flagged], limit: int) -> list[Entry]:
    """At most `limit` entries, spread across the upstream keys: the keys by their newest
    change, newest first, then by key; each key gives one entry, then a second each, and
    so on. A key's entries come together, by the upstream version their row stood behind,
    then by memory key."""
    groups: dict[str, list[Flagged]] = {}
    for f in flagged:
        groups.setdefault(f.note.edge.to_key, []).append(f)
    order = sorted(
        groups, key=lambda k: (-max(_newest(f).changed_at for f in groups[k]).timestamp(), k)
    )
    for key in order:
        groups[key].sort(
            key=lambda f: ((t.version if (t := _newest(f).then) else 0), f.row.memory_key)
        )
    ranked = [
        (turn, rank, f) for rank, key in enumerate(order) for turn, f in enumerate(groups[key])
    ]
    taken = sorted(ranked, key=lambda r: (r[0], r[1]))[:limit]
    taken.sort(key=lambda r: (r[1], r[0]))
    return [_entry(f, len(groups[f.note.edge.to_key])) for _, _, f in taken]


def _entry(f: Flagged, flagged_in_group: int) -> Entry:
    """The entry of one note: the dependent row as its target, the edge's newest change
    as its `upstream`, with the call that keeps the row resting on the edge, and the row's
    kind and its own refuted or set-aside state."""
    change = _newest(f)
    call = upstream.keep_call(keep_args(f.row.namespace, f.note))
    dependent = f.note.dependent
    return Entry(
        kind=UPSTREAM_CHANGED,
        target_kind="memory",
        target_key=f.row.memory_key,
        agent=f.row.agent,
        ref=f.note.dependent.memory_id,
        revision=None,
        state=change.kind,
        label=f.row.memory_key,
        waiting_since=to_naive_utc(change.changed_at),
        user_id=f.row.user_id,
        session_id=f.row.session_id,
        upstream=upstream.change_entry(f.note, change, f.others, call).model_dump(),
        # A row revised and refuted holds two changes on the note.
        upstream_changed_rows=len({c.row.memory_id for c in f.note.changes}),
        upstream_dependents_flagged=flagged_in_group,
        dependent_kind=dependent.memory_type if dependent.memory_type in KIND_TYPES else None,
        dependent_state=dependent.state or None,
    )


class UpstreamRead(tuple[int, bool, list[Entry]]):
    """The kind's answer with the changed upstream keys it counted (`Counted.groups`)."""

    groups: int


async def list_upstream_changed(
    org: str, namespace: str, limit: int, caller: Caller, *, upstream_key: str | None = None
) -> UpstreamRead:
    """The notes of the namespace's rows, each an entry, spread across the upstream keys:
    their count, whether the walk was capped, and at most `limit` entries; a `limit` of 0
    counts only, reading plainly unless the caller reads sequentially. The walk runs for
    what is left of the op's budget, at most `SLICE_S`. `also_settles_other_writers` counts
    the rows the caller did not write, so the read is the caller's own."""
    mode: Mode = "list" if limit else "count"
    found = Evaluation([], False)
    if upstream_key is not None or await _holds_counted_edge(org, namespace, mode):
        found = await evaluate(
            org,
            namespace,
            scope=request_scope(),
            slice_s=min(SLICE_S, request_time_left_s("namespace.worklist") - MARGIN_S),
            mode=mode,
            op="namespace.worklist",
            upstream_key=upstream_key,
        )
    answer = UpstreamRead((len(found.flagged), found.capped, _spread(found.flagged, limit)))
    answer.groups = found.groups
    return answer


async def _holds_counted_edge(org: str, namespace: str, mode: Mode) -> bool:
    """Whether the namespace may hold a counted edge, read as the walk reads: a false is
    exact, so the walk is skipped."""
    with _reads(mode):
        return await operator_edges.any_counted_edge(org, namespace)


class UpstreamCount(NamedTuple):
    """`memory.health`'s count: the notes (None when the count failed), whether that is a
    floor, and whether the namespace may hold a counted edge (None when that read
    failed)."""

    flagged: int | None
    lower_bound: bool
    edges: bool | None


async def count_upstream_flagged(org: str, namespace: str, *, scope: ReadFilters) -> UpstreamCount:
    """The notes of the namespace's rows inside `scope`, read plainly: 0 after one
    statement where no counted edge exists, else a count bounded by what is left of
    `memory.health`'s budget, at most `HEALTH_SLICE_S`, and a floor when cut."""
    try:
        with plain_reads():
            edges = await operator_edges.any_counted_edge(org, namespace)
    except Exception as e:  # noqa: BLE001 — the count is one part of the report
        degradations.partial("memory.health", "upstream_unavailable", type(e).__name__)
        return UpstreamCount(None, False, None)
    if not edges:
        return UpstreamCount(0, False, False)
    slice_s = min(HEALTH_SLICE_S, request_time_left_s("memory.health") - HEALTH_MARGIN_S)
    if slice_s <= 0:
        return UpstreamCount(0, True, True)
    try:
        found = await evaluate(
            org, namespace, scope=scope, slice_s=slice_s, mode="count", op="memory.health"
        )
    except Exception as e:  # noqa: BLE001 — the count is one part of the report
        degradations.partial("memory.health", "upstream_unavailable", type(e).__name__)
        return UpstreamCount(None, False, True)
    return UpstreamCount(len(found.flagged), found.capped, True)


async def dependents_total(org: str, namespace: str, key: str, *, scope: ReadFilters) -> int:
    """The counted edges into `key` whose `from_key` holds a live row inside `scope`: the
    edges into the key, then the versions at their source keys."""
    edges = [e for e in await operator_edges.edges_into(org, namespace, [key]) if counted(e)]
    if not edges:
        return 0
    versions, _ = await upstream_reads.ladder_versions(
        org, namespace, sorted({e.from_key for e in edges}), scope=scope
    )
    held = upstream.held_keys(versions, datetime.now(UTC))
    return sum(e.from_key in held for e in edges)
