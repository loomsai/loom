"""When a namespace's entity graph last moved, and whether a projection of it is in flight.

`facts.traverse` remembers a walk for a minute. A walk read before a graph write must not
be served after it, and a walk should not start while a projection a `memory.set` left
running is still landing. The write and the walk rarely land on the same Loom process, so
both are recorded in a store every process reads: under the Postgres authority
`loom.graph_inflight` and `loom.graph_writes`, stamped by the Postgres clock, and under the
ClickHouse authority `loom.graph_projections`, stamped by the ClickHouse server's clock
(server/memory/store/graph_projections.py):

- each projection in flight: recorded before the `memory.set` that starts it answers.
  Its end records the namespace's write first and then clears it, so a walk that sees it
  cleared also sees the write.
- any other graph write (a graph mutation, an insert into a graph table): recorded
  within `_FLUSH_S`, one flush at a time, the writes of a burst together. The inserts
  reach `observe_insert`, which `server/wiring.py` registers on the ClickHouse client.
- a change to what a memory row holds. A walk follows a pair only while a live row names
  it at its current value (`store.graph_support`), so a row that stops holding, holds
  again or holds another value moves the graph with no insert into a graph table. An
  insert into `loom.memory` of a row that holds no edge (deleted, retired, rejected,
  proposed, expired, ended) reaches `observe_insert`; a write that leaves a holder with
  another value or makes a row a holder again calls `note_rows` where it writes. A
  write over a live row that retires nothing and changes no value records nothing, so
  remembered walks stay. A row that expires, whose validity ends or that passes the
  retention window does so with no write: a remembered walk can serve its pairs until
  the walk's own lifetime ends.

A walk takes its stamp from the store's clock in its first read, before it reads the
graph, so a stamp is compared only with the clock that wrote it. What must count as a
write at the walk (a write of this process not recorded yet, a projection still in flight
after the wait or waited out before) is `LastWrite.write_now`, never a stamp.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Coroutine, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core import pg
from server.core.background import TaskSet
from server.memory.app.graph_holders import holds_edges, holds_graph_facts
from server.memory.store import graph_projections

log = logging.getLogger("loom.graph_write_marks")

STALE_PENDING_S = 15.0
_POLL_S = 0.1
# How soon a graph write is recorded, and how soon again after a failed flush, seconds.
_FLUSH_S = 0.02
_RETRY_S = 1.0
FLUSH_QUERY_TAG = "graph_write_marks.flush"
END_QUERY_TAG = "graph_write_marks.end"
_ends = TaskSet()
_flushes = TaskSet()

_unrecorded: set[tuple[str, str]] = set()
_recording: set[tuple[str, str]] = set()
_timer: asyncio.TimerHandle | None = None
# Projections a walk here waited out in full (their process most likely died):
# later walks do not wait on them again but count them as a write at the walk,
# so no walk is served or remembered while they are recorded. Token -> monotonic
# expiry.
_waited_out: dict[str, float] = {}
# Namespaces with a tracked projection running in this process, and how many: the
# projection's end records the write, so its inserts are not recorded one by one.
_projecting: dict[tuple[str, str], int] = {}

# The entity-graph tables: an insert into one marks its namespace's graph as written.
GRAPH_TABLES = frozenset(
    {
        "loom.entity_edges",
        "loom.entity_edge_memories",
        "loom.entity_triples",
        "loom.entity_triple_memories",
    }
)

# A row of it that holds no edge marks its namespace's graph as written.
MEMORY_TABLE = "loom.memory"
# What `holds_edges` reads of a row.
_HOLDER_COLUMNS = ("status", "tombstoned_at", "expires_at", "valid_to")


def namespaces_of_rows(table: str, rows: list[dict[str, Any]]) -> set[tuple[str, str]]:
    """(org, namespace) pairs a graph-table insert touches; empty for other tables or rows
    without both columns. Looks at the first rows only — a bulk insert writes one
    namespace."""
    if table not in GRAPH_TABLES or not rows:
        return set()
    out: set[tuple[str, str]] = set()
    for r in rows[:64]:
        org, ns = r.get("org"), r.get("namespace")
        if org and ns:
            out.add((str(org), str(ns)))
    return out


def observe_insert(table: str, rows: list[dict[str, Any]]) -> None:
    """After a successful insert: note a graph write for the entity-graph tables, and
    for the `loom.memory` rows that hold no edge."""
    for org, ns in namespaces_of_rows(table, rows):
        note_write(org, ns)
    if table == MEMORY_TABLE:
        mark_rows(r for r in rows if not holds_edges(r))


def note_rows(rows: Iterable[Mapping[str, Any]]) -> None:
    """A graph write to the namespace of each of `rows` (`loom.memory` rows): what they
    hold changed, by a write that may leave them holding their facts again. The
    single-valued relations such a row links are settled beside the response
    (`graph_settle.hold_again`). For a caller whose rows are in ClickHouse: one called
    at the commit marks there (`mark_rows`) and settles once they have landed
    (`settle_rows`). Never raises."""
    rows = list(rows)
    mark_rows(rows)
    settle_rows(rows)


def mark_rows(rows: Iterable[Mapping[str, Any]]) -> None:
    """The graph write of `note_rows` alone, for a caller at the commit: a call that
    fails after it still drops the walks remembered before."""
    for org, ns in {(str(r.get("org") or ""), str(r.get("namespace") or "")) for r in rows}:
        note_write(org, ns)


def settle_rows(rows: Iterable[Mapping[str, Any]]) -> None:
    """The settle of `note_rows` alone, once `rows` are in ClickHouse: under the
    Postgres authority a commit comes before its publication, and a settle that ran
    then would read the rows these replace."""
    # Imported here: graph_settle reaches the triple writers, which import this module.
    from server.memory.app import graph_settle

    graph_settle.hold_again(rows)


def note_revision(previous: Any, row: Mapping[str, Any], content_sha256: str) -> None:
    """A graph write when `row`, holding `content_sha256`, replaces a `previous` version
    (a `MemoryRow`) that held another value or held no edge. The replaced value's pairs
    lost their row; a row that holds edges again gives its pairs back, and the pairs it
    already links get no new edge. A row that keeps its value and held no graph fact
    before (expired, ended or 'high') may hold its facts again: its single-valued
    relations are settled, as `note_rows` settles them, and with the same two halves
    for a caller at the commit (`mark_revision`, `settle_revision`). Never raises."""
    mark_revision(previous, row, content_sha256)
    settle_revision(previous, row, content_sha256)


def _held_before(previous: Any) -> dict[str, Any]:
    return {c: getattr(previous, c, None) for c in _HOLDER_COLUMNS}


def _revalued(previous: Any, content_sha256: str) -> bool:
    return str(getattr(previous, "content_sha256", "")) != str(content_sha256)


def mark_revision(previous: Any, row: Mapping[str, Any], content_sha256: str) -> None:
    """The graph write of `note_revision` alone."""
    if _revalued(previous, content_sha256) or not holds_edges(_held_before(previous)):
        mark_rows([row])


def settle_revision(previous: Any, row: Mapping[str, Any], content_sha256: str) -> None:
    """The settle of `note_revision` alone, once `row` is in ClickHouse."""
    # A revised value is reconciled by its own write, which keeps one value current.
    was = {**_held_before(previous), "sensitivity": getattr(previous, "sensitivity", None)}
    if not _revalued(previous, content_sha256) and not holds_graph_facts(was):
        settle_rows([row])


@dataclass(frozen=True)
class LastWrite:
    """What a walk checks its memo against: the namespace's last graph write recorded
    (`written`), the store's clock at the walk's first read (`started`, the walk's
    stamp), and under the Postgres authority the namespace's write generation (None
    otherwise). `write_now`: count as a graph write at this walk."""

    written: datetime | None
    started: datetime
    generation: int | None = None
    write_now: bool = False


def note_write(org: str, namespace: str) -> None:
    """A graph write to (org, namespace) landed now. Never raises."""
    if org and namespace and (org, namespace) not in _projecting:
        _unrecorded.add((org, namespace))
        _arm(_FLUSH_S)


def _arm(delay_s: float) -> None:
    global _timer
    if _timer is not None or _recording:
        return  # the flush in flight arms the next one
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # no loop (sync caller): recorded by an explicit flush_now()
    _timer = loop.call_later(delay_s, _fire)


def _fire() -> None:
    global _timer
    _timer = None
    try:
        _flushes.spawn(_timed_flush(), name="loom-graph-marks-flush", detached=True)
    except RuntimeError:
        return


async def _timed_flush() -> None:
    from server.core.ch import set_query_tag

    set_query_tag(FLUSH_QUERY_TAG)
    await flush_now()


async def flush_now() -> bool:
    """Record the writes noted so far; False when that failed (they are retried)
    or another flush is in flight."""
    if _recording:
        return False
    _recording.update(_unrecorded)
    _unrecorded.clear()
    ok = True
    if _recording:
        try:
            await graph_projections.note_writes(sorted(_recording))
        except Exception as e:  # noqa: BLE001 — the writes stay unrecorded and are retried
            log.warning("graph writes not recorded (non-fatal, %d): %s", len(_recording), e)
            _unrecorded.update(_recording)
            ok = False
        _recording.clear()
    if _unrecorded:
        _arm(_FLUSH_S if ok else _RETRY_S)
    return ok


def track(
    org: str, namespace: str, projection: asyncio.Task[Any] | None
) -> Coroutine[Any, Any, None]:
    """The coroutine a write awaits before it answers: it records `projection` in
    flight for every process, and ends the record once `projection` is done (at
    once without one). Never raises."""
    if projection is not None:
        key = (org, namespace)
        _projecting[key] = _projecting.get(key, 0) + 1
        # Registered before the end's callback, so the end's write is recorded.
        projection.add_done_callback(lambda _t: _projected(key))

    async def _begin() -> None:
        begun = time.monotonic()
        token, certain = None, True
        try:
            token = await graph_projections.begin(org, namespace, stale_s=STALE_PENDING_S)
        except graph_projections.BeginUncertain as e:
            token, certain = e.token, False  # it may have committed: ended all the same
            log.warning("graph projection begin uncertain (non-fatal): %s", e)
        except Exception as e:  # noqa: BLE001 — the write never fails on its in-flight mark
            log.warning("graph projection mark not written (non-fatal): %s", e)
        # No walk waits on a begin that recorded nothing: it counts as a write now, and
        # again at its end. An uncertain begin is ended all the same. In Postgres it also
        # counts as a write now, since nothing else marks a row it may not have inserted;
        # in the KeeperMap it does not, as a second Keeper write would wait on the same
        # slow Keeper.
        if token is None or (not certain and pg.enabled()):
            await _record_write(org, namespace)
        if projection is None:
            end_pending(org, namespace, token, begun, certain)
        else:
            projection.add_done_callback(
                lambda _t: end_pending(org, namespace, token, begun, certain)
            )

    return _begin()


def _projected(key: tuple[str, str]) -> None:
    left = _projecting.pop(key, 1) - 1
    if left:
        _projecting[key] = left


async def _record_write(org: str, namespace: str) -> None:
    try:
        await graph_projections.note_writes([(org, namespace)])
    except Exception as e:  # noqa: BLE001 — retried by the flush
        log.warning("graph write not recorded (non-fatal): %s", e)
        note_write(org, namespace)


async def record_write_now(org: str, namespace: str) -> None:
    """(org, namespace)'s graph changed now: the write is recorded, so remembered walks
    drop on every replica. Raises when it cannot be: for a change that must not answer
    before every replica would see it (`entity.decide`)."""
    await graph_projections.note_writes([(org, namespace)])


def end_pending(
    org: str, namespace: str, token: str | None, begun: float, certain: bool = True
) -> None:
    if token is None:
        note_write(org, namespace)  # counted as a write at its begin, and again now
        return
    end = _end(org, namespace, token, begun, certain)
    try:
        _ends.spawn(end, name="loom-graph-end", detached=True)
    except RuntimeError:
        # No loop: the record goes stale after STALE_PENDING_S.
        note_write(org, namespace)


async def _end(org: str, namespace: str, token: str, begun: float, certain: bool) -> None:
    from server.core.ch import set_query_tag

    set_query_tag(END_QUERY_TAG)  # a detached task: its own context
    try:
        # The write first: a walk that sees the projection ended sees its write.
        await graph_projections.note_writes([(org, namespace)])
        await graph_projections.end(
            org,
            namespace,
            token,
            held_s=time.monotonic() - begun,
            stale_s=STALE_PENDING_S,
            certain=certain,
        )
    except Exception as e:  # noqa: BLE001 — detached; the record goes stale after STALE_PENDING_S
        log.warning("graph projection end not written (non-fatal): %s", e)
        note_write(org, namespace)  # the flush retries the write


async def drain(timeout_s: float) -> int:
    """Shutdown: the ends and writes still being recorded land (at most
    `timeout_s`), so no walk on another process waits on a projection this one
    finished."""
    await asyncio.sleep(0)  # the done callbacks of a projection just drained spawn its end
    live = [t for t in (*_ends, *_flushes) if not t.done()]
    if _unrecorded:
        live.append(asyncio.ensure_future(flush_now()))
    if live:
        await asyncio.wait(live, timeout=timeout_s)
    return len(live)


async def last_write(org: str, namespace: str, *, wait_s: float) -> LastWrite:
    """The graph writes to (org, namespace) any process recorded, read after waiting at
    most `wait_s` for the projections of it in flight in any process when this is
    called. One still in flight after the wait, one a walk here already waited out, or
    a write of this process not recorded yet sets `write_now`."""
    deadline = time.monotonic() + wait_s
    own = (org, namespace) in _unrecorded or (org, namespace) in _recording
    snap = await graph_projections.snapshot(org, namespace, stale_s=STALE_PENDING_S)
    started = snap.now
    now = time.monotonic()
    if any(_waited_out.get(t, 0.0) > now for t in snap.busy):
        # Waited out once already: not waited on again, still a write.
        return LastWrite(snap.written, started, snap.generation, write_now=True)
    snap, busy = await _polled(org, namespace, snap, deadline)
    if busy:
        _remember_waited_out(busy)
    return LastWrite(snap.written, started, snap.generation, write_now=own or bool(busy))


async def wait_projections(org: str, namespace: str, *, wait_s: float) -> None:
    """Return once the projections of (org, namespace) in flight in any process when this
    is called have ended, or after `wait_s`. Unlike `last_write`, it waits on one a walk
    here gave up on too, and marks none as waited out. With no time left it reads nothing."""
    if wait_s <= 0:
        return
    deadline = time.monotonic() + wait_s
    snap = await graph_projections.snapshot(org, namespace, stale_s=STALE_PENDING_S)
    await _polled(org, namespace, snap, deadline)


async def _polled(
    org: str, namespace: str, snap: graph_projections.Snapshot, deadline: float
) -> tuple[graph_projections.Snapshot, set[str]]:
    """The namespace read again until the projections in flight at `snap` have ended or
    `deadline` passes: the last read, and those still in flight. Only those: one that
    began after `snap` is after the caller."""
    busy = set(snap.busy)
    while busy and (left := deadline - time.monotonic()) > 0:
        await asyncio.sleep(min(_POLL_S, left))
        snap = await graph_projections.snapshot(org, namespace, stale_s=STALE_PENDING_S)
        busy &= snap.busy
    return snap, busy


def _remember_waited_out(tokens: set[str]) -> None:
    now = time.monotonic()
    if len(_waited_out) > 1024:
        for t in [t for t, until in _waited_out.items() if until <= now]:
            del _waited_out[t]
    for t in tokens:
        _waited_out[t] = now + STALE_PENDING_S


def _reset_for_tests() -> None:
    global _timer
    _unrecorded.clear()
    _recording.clear()
    _waited_out.clear()
    _projecting.clear()
    if _timer is not None:
        _timer.cancel()
        _timer = None


__all__ = [
    "STALE_PENDING_S",
    "LastWrite",
    "drain",
    "end_pending",
    "flush_now",
    "last_write",
    "mark_revision",
    "mark_rows",
    "note_revision",
    "note_rows",
    "note_write",
    "record_write_now",
    "settle_revision",
    "settle_rows",
    "track",
    "wait_projections",
]
