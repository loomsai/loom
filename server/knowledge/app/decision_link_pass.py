"""The decision-link pass: per org, the namespaces rests_on edges name (the org's link
probe); in each one due, the keys left to retry, the keys a lapse reached (a range read of
the namespace's live decision rows) and the keys whose versions changed since the head
cursor (a delta read), kept to the keys an edge with a live row names (the reverse table,
for those keys only); for each, the documents resting on it planned
(`decision_marks.plan_document`) and claimed only when the plan writes something, marks
and edge versions written in one wave per claim. A key this process planned is planned
again only when the versions its state was computed from, or its live edges, changed.
After a cold start a backfill covers the versions since the low-water mark the pass
cursor holds, once every due namespace had its fresh changes read. A rolling full sweep,
resumed from the pass cursor, checks every linked key once a day. The process holds
cursors and the keys of the last 10 minutes per namespace, never a namespace's linked
keys. Idempotent and resumable; skips a quiet namespace by its memory and record write
marks, its link probe and its next lapse, never while its last head read was cut. Writes
nothing until every replica reads the decision cause. Every time it holds is naive UTC.

`settle_documents` serves the reconcile's `settle` focus items: the pages an erasure or a
decision purge names, whose decision marks close `decision_gone` and stop naming a
decision that holds no row.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta
from typing import Any, Final

from server.core import leases, namespace_write_marks, org_registry
from server.core.background import gather_or_cancel
from server.core.datetimes import naive_utc_now, to_naive_utc_second
from server.knowledge.app import decision_gate, link_targets
from server.knowledge.app.mark_writes import WavePlan, for_each_claimed_wave
from server.knowledge.domain import marks
from server.knowledge.domain.anchor_rows import version_after
from server.knowledge.domain.decision_links import join_address, split_address
from server.knowledge.domain.decision_marks import (
    CAUSE,
    Move,
    Now,
    addresses_in,
    plan_document,
    scrub_move,
)
from server.knowledge.domain.document_links import READ_SLACK_S, EdgeFacts
from server.knowledge.domain.marks import Close, Mark
from server.knowledge.domain.sections import DOCUMENT_KEY
from server.knowledge.store import document_links, document_marks
from server.knowledge.store.document_links import RESTS_ON, LinkRow
from server.knowledge.store.document_marks import DocIdentity, DocRow, MarkRow, OpenMarkRow
from server.memory.app import decision_targets
from server.memory.app.decision_targets import KeyState
from server.memory.domain.upstream import ChangeCursor, DecisionLapses, LapseCursor
from server.workers import pass_context
from server.workers.status import record_pass, set_worker_identity

log = logging.getLogger(__name__)

WORKER: Final = "doc_decision_links"
CHANGED_MAX: Final = 2000  # not a setting: keys one namespace's check plans in a pass
SWEEP_KEYS: Final = 2000  # not a setting: keys the full sweep checks in a pass
STOP_SHARE: Final = 0.8  # no namespace starts past 80% of the deadline
NAMESPACE_LEASE_TTL_S: Final = 120  # not a setting: the lease one namespace's turn holds
SEEN_MAX: Final = 5000  # not a setting: namespaces _SEEN holds, one entry a target namespace
DONE_MAX: Final = 5000  # not a setting: planned keys one entry keeps for the head's overlap
ORGS_TTL_S: Final = 600  # not a setting: the orgs holding rests_on edges are read again after
FULL_SWEEP_S: Final = 86400  # not a setting: a sweep cycle starts this long after the last began
# not a setting: a delta read reaches back 10 minutes, since a version can reach ClickHouse
# after a newer one (drawn before an embedder call, a scan or a Postgres publication); a
# cold start's floor sits as far below the low-water mark; the sweep backs both up
DELTA_OVERLAP_NS: Final = 600 * 10**9
DECISION_PLANES: Final = ("memory", "record")  # the planes a decision changes in
# not a setting: passes in a row a target's check may fail (10 minutes at 20 s) before the
# low-water mark leaves it out
FAILING_PASSES: Final = 30
ORGS_AT_ONCE: Final = 8  # not a setting: orgs whose probes are read together
CURSOR_MAX: Final = 160  # not a setting: what _write_cursor may write; under MAX_CURSOR
# The counts a pass's status row keeps (server.workers.status.PUBLIC_COUNTS).
PUBLIC: Final = frozenset(
    {
        "links_checked",
        "marks_opened",
        "marks_updated",
        "parts_closed",
        "namespaces",
        "namespaces_skipped_quiet",
        "namespaces_behind",
        "oldest_unchecked_s",
        "targets_failing",
        "low_water_age_s",
    }
)

Target = tuple[str, str]  # (org, target namespace)
DocKey = tuple[str, str]  # (namespace, source_uri)
# the namespace of the target that stands for what a failed org probe could not list; no
# namespace is named ''
_UNLISTED: Final = ""
_EPOCH: Final = datetime(1970, 1, 1)
_KEY_HEX: Final = re.compile(r"[0-9a-f]{16}")  # a target key in the sweep's cursor


@dataclass(slots=True)
class _Seen:
    """What this process last did in one target namespace: cursors and the keys planned
    inside the head's overlap, never the namespace's linked keys, so its size follows the
    change rate, not the edge count. Losing it (a restart, a handover, an eviction) costs
    a cold start: the head read from 10 minutes back and the lapse read from the
    low-water mark in the first pass, then a backfill of versions from the same floor, so
    no change and no lapse is lost."""

    mark: datetime | None = None  # the memory and record write mark at the last check
    probe: int = 0  # the link probe at the last check
    head: ChangeCursor | None = None  # where the next delta read starts; None: a cold start
    # the last check's head read stopped short of its read time (cut by its limit, or not
    # made for want of room): the namespace stays due until a head read reaches it
    cut: bool = False
    first: int = 0  # the head's first start, epoch ns (the cold start)
    covered: int = 0  # the head has read every version before it, epoch ns
    backfill: tuple[ChangeCursor, int] | None = None  # (cursor, until): versions before `first`
    lapse: LapseCursor | None = None  # lapses from it on are not read yet
    next_lapse: datetime | None = None  # the earliest lapse ahead among the live decision rows
    # key -> (fingerprint, live edges, change version) as planned, while the head can read it
    done: dict[str, tuple[str, int, int]] = field(default_factory=dict)
    retry: dict[str, int] = field(default_factory=dict)  # key -> its oldest unplanned change, ns

    @property
    def through(self) -> int | None:
        """Every change and lapse before it is planned or in `retry`, epoch ns: what the
        pass cursor's low-water mark takes. None for an entry no head read has started
        (one the sweep made to hold lagging or busy keys): it bounds nothing."""
        if self.head is None:
            return None
        bounds = [self.covered, *self.retry.values()]
        if self.lapse is not None:
            bounds.append(_ns(self.lapse.at))
        if self.backfill is not None:
            bounds.append(self.backfill[0].version)
        return min(bounds)

    def copy(self) -> _Seen:
        """A copy a check changes, remembered only once the check ends."""
        return replace(self, done=dict(self.done), retry=dict(self.retry))


_SEEN: OrderedDict[Target, _Seen] = OrderedDict()  # least recently checked first
# _THROUGH and _FAILS keep to the targets the probes list (an org whose probe failed keeps
# its last), pruned at each pass's end (`_prune`): they grow with the targets read.
_THROUGH: dict[Target, int] = {}  # each target's last `through`, kept past an eviction
_FAILS: dict[Target, int] = {}  # each target's passes in a row with a failed step
_FAILED_NOW: set[Target] = set()  # the targets counted in _FAILS this pass, emptied at its start
_LAST_CURSOR: dict[str, Any] | None = None  # the cursor this process last wrote
_ORGS: tuple[float, list[str]] | None = None  # (monotonic read time, orgs with rests_on edges)
_CURSOR_WARNED = False


def _now_s() -> int:
    """The wall clock in epoch seconds, from the clock every other time comes from."""
    return _ns(naive_utc_now()) // 10**9


def _ns(dt: datetime) -> int:
    """A naive UTC time as epoch ns, to the microsecond."""
    return (dt - _EPOCH) // timedelta(microseconds=1) * 1000


def _time(ns: int) -> datetime:
    """Epoch ns as a naive UTC time, to the microsecond."""
    return _EPOCH + timedelta(microseconds=ns // 1000)


def _remember(target: Target, seen: _Seen) -> None:
    _SEEN[target] = seen
    _SEEN.move_to_end(target)
    if (through := seen.through) is not None:
        _THROUGH[target] = through
        _FAILS[target] = 0
    while len(_SEEN) > SEEN_MAX:
        _SEEN.popitem(last=False)


def _failed(target: Target) -> None:
    """Count a failed step of `target`, at most once a pass. A LeaseBusy is not counted:
    another process is checking the target, and `w` must not pass the changes it has not
    planned yet, which a cold start after that process stops reads from `w`."""
    if target not in _FAILED_NOW:
        _FAILED_NOW.add(target)
        _FAILS[target] = _FAILS.get(target, 0) + 1


def _unread(orgs: Collection[str]) -> list[Target]:
    """The targets of `orgs`, whose probes failed this pass, each counted as failing: the
    ones `_THROUGH` or `_FAILS` holds, and `(org, _UNLISTED)` for any they hold nothing
    for, which keeps `w` at no more than the previous mark, as a target not checked yet
    does. A failed probe shows no namespace gone, so they stay in the low-water mark."""
    unread = sorted(
        {t for t in (*_THROUGH, *_FAILS) if t[0] in orgs} | {(org, _UNLISTED) for org in orgs}
    )
    for t in unread:
        _failed(t)
    return unread


def _oldest(m: Mapping[str, int], n: int) -> list[tuple[str, int]]:
    """The `n` entries of `m` with the smallest (value, key)."""
    return sorted(m.items(), key=lambda kv: (kv[1], kv[0]))[: max(n, 0)]


def _trim(
    done: dict[str, tuple[str, int, int]], *, older_than: int
) -> dict[str, tuple[str, int, int]]:
    """`done` without the keys whose change the head can no longer read again, then
    without the oldest past DONE_MAX."""
    kept = {k: v for k, v in done.items() if v[2] >= older_than}
    if len(kept) > DONE_MAX:
        newest = sorted(kept.items(), key=lambda kv: (kv[1][2], kv[0]))[-DONE_MAX:]
        kept = dict(newest)
    return kept


# {"a": [i, h], "s": {"n": [i, h, k] | null, "b": epoch_s, "d": epoch_s}, "w": epoch_s}
#   a: the ring's last checked target; s.n: the sweep's next target and the last target
#   key it checked there ('' at a namespace's start); s.b, s.d: when the cycle began,
#   ended; w: every decision change and lapse of every target before it was planned
#   (or is retried by a live process), the floor of a cold start.
#   i: index in the sorted targets; h: _tag(org, ns); k: 16 hex of a target key or ''.
def _tag(target: Target) -> str:
    """The first 8 hex of sha256(org \\0 namespace): a target's check in the cursor."""
    return hashlib.sha256(f"{target[0]}\0{target[1]}".encode()).hexdigest()[:8]


def _position(targets: Sequence[Target], i: int, h: str) -> tuple[int, bool]:
    """(index, same): `i` when the target there still has tag `h`; else the index of the
    target with tag `h` (the list moved); else `min(i, len(targets))`, the target that
    followed a removed one, with `same` False (the key cursor then restarts at '')."""
    if 0 <= i < len(targets) and _tag(targets[i]) == h:
        return i, True
    for j, t in enumerate(targets):
        if _tag(t) == h:
            return j, True
    return min(max(i, 0), len(targets)), False


def _read_cursor(raw: str) -> dict[str, Any]:
    """The cursor `_write_cursor` wrote. One that does not parse (a value cut short, a
    hand edit) is logged once at warning and replaced by the last cursor this process
    wrote, which keeps the sweep's start and the low-water mark; with none (a fresh
    process) it is `{}`, the first run's cursor. A part of the wrong shape (a hand edit
    that still parses) reads as absent, as `_ring` reads `a`: a sweep position the sweep
    cannot resume from starts a new cycle, a `w` that is no integer is no mark."""
    global _CURSOR_WARNED
    try:
        got = json.loads(raw) if raw else None
    except ValueError:
        got = None
        if not _CURSOR_WARNED:
            _CURSOR_WARNED = True
            log.warning("%s: unreadable cursor, resuming from this process's last", WORKER)
    if not isinstance(got, dict):
        return json.loads(json.dumps(_LAST_CURSOR)) if _LAST_CURSOR else {}
    if not _resumable(got.get("s")):
        got.pop("s", None)
    if not isinstance(got.get("w"), int):
        got.pop("w", None)
    return got


def _resumable(sweep: Any) -> bool:
    """Whether `sweep` is a position `sweep_step` resumes from: its `n` None, or [index,
    tag, '' or the 16 hex of a target key]."""
    if not isinstance(sweep, dict):
        return False
    n = sweep.get("n")
    return n is None or (
        isinstance(n, list)
        and len(n) == 3
        and isinstance(n[0], int)
        and isinstance(n[1], str)
        and isinstance(n[2], str)
        and (n[2] == "" or _KEY_HEX.fullmatch(n[2]) is not None)
    )


def _write_cursor(cursor: Mapping[str, Any]) -> str:
    """Compact JSON of fixed-width positions, tags, keys and times, kept as the last
    cursor this process wrote."""
    global _LAST_CURSOR
    text = json.dumps(cursor, separators=(",", ":"), sort_keys=True)
    assert len(text) <= CURSOR_MAX, text
    _LAST_CURSOR = json.loads(text)
    return text


def _prune(counted: Collection[Target]) -> None:
    """Drop the bounds and failure counts of the targets out of `counted`: the namespaces
    a probe read shows gone, and the orgs no longer listed or now refused."""
    keep = set(counted)
    for kept in (_THROUGH, _FAILS):
        for t in [t for t in kept if t not in keep]:
            del kept[t]


def _low_water(
    targets: Sequence[Target], low_water: int | None, refused: Collection[str] | None
) -> tuple[int | None, int]:
    """(the cursor's new `w` in epoch seconds, the targets left out for failing): the
    least `_THROUGH` over the targets counted, no more than `low_water` while a counted
    target has none yet (None with neither). A refused target, and one failing
    FAILING_PASSES passes in a row, is not counted."""
    taken = [t for t in targets if org_registry.takes_work(t[0], refused)]
    failing = [t for t in taken if _FAILS.get(t, 0) >= FAILING_PASSES]
    counted = [t for t in taken if _FAILS.get(t, 0) < FAILING_PASSES]
    if not counted:
        return low_water, len(failing)
    bounds = [_THROUGH[t] // 10**9 for t in counted if t in _THROUGH]
    if any(t not in _THROUGH for t in counted):
        if low_water is None:
            return None, len(failing)
        bounds.append(low_water)
    w = min(bounds)
    return (w if w > 0 else low_water), len(failing)


async def run(worker: str = WORKER) -> dict[str, Any]:
    """One pass; its outcome counts the links checked, the marks opened and updated, the
    parts closed and the namespaces checked, skipped quiet and left behind."""
    from server.workers.registry import pass_deadline_seconds

    with record_pass(worker) as rec:
        started = time.monotonic()
        stop_at = started + STOP_SHARE * pass_deadline_seconds(worker)
        if not await decision_gate.links_open():
            pass_context.mark_idle()
            rec.outcome = {"idle": "fleet_gate"}
            return rec.outcome
        refused = await org_registry.work_refused()
        if refused is None:  # a shut cell gate: nothing may be taken
            pass_context.mark_idle()
            rec.outcome = {"idle": "cell_gate"}
            return rec.outcome
        _FAILED_NOW.clear()
        counts: Counter[str] = Counter()
        orgs = await _orgs(refused)
        if orgs is None:
            rec.outcome = dict(counts)
            return rec.outcome
        probes, write_marks = await _probes(orgs)
        targets = sorted((org, ns) for org, found in probes.items() for ns in found)
        cursor = _read_cursor(pass_context.resume_cursor())
        w = cursor.get("w")
        low_water = w if isinstance(w, int) and w > 0 else None
        ring = _ring(targets, cursor.get("a"))
        for i in ring:
            pass_context.check_stop()
            if time.monotonic() > stop_at:
                pass_context.mark_behind()
                break
            org, ns = targets[i]
            await check_namespace(
                org,
                ns,
                counts,
                refused,
                mark=write_marks[org].get(ns),
                probe=probes[org].get(ns, 0),
                low_water=low_water,
            )
            cursor["a"] = [i, _tag(targets[i])]
            pass_context.set_cursor(_write_cursor(cursor))
        for i in ring:  # phase 2: the backfills, once every due namespace read its head
            if time.monotonic() > stop_at:
                break
            if (seen := _SEEN.get(targets[i])) is not None and seen.backfill is not None:
                await backfill_step(*targets[i], counts, refused)
        if time.monotonic() < stop_at:

            def save() -> None:
                pass_context.set_cursor(_write_cursor(cursor))

            await sweep_step(
                targets, cursor.setdefault("s", {}), counts, refused, until=stop_at, save=save
            )
        counted = [*targets, *_unread({org for org in orgs if org not in probes})]
        _prune(counted)
        new_w, counts["targets_failing"] = _low_water(counted, low_water, refused)
        if new_w is None:
            cursor.pop("w", None)
        else:
            cursor["w"] = new_w
        counts["low_water_age_s"] = max(0, _now_s() - new_w) if new_w else 0
        pass_context.set_cursor(_write_cursor(cursor))
        pass_context.public_counts(**{k: n for k, n in counts.items() if k in PUBLIC})
        rec.outcome = dict(counts)
        return rec.outcome


def _ring(targets: Sequence[Target], last: Any) -> list[int]:
    """The target indices in ring order, after the target the cursor checked last."""
    start = 0
    if isinstance(last, list) and len(last) == 2 and isinstance(last[0], int):
        i, same = _position(targets, last[0], str(last[1]))
        start = i + 1 if same else i
    start = start % len(targets) if targets else 0
    return [*range(start, len(targets)), *range(start)]


async def _orgs(refused: Collection[str]) -> list[str] | None:
    """The orgs holding rests_on edges, read again after ORGS_TTL_S; a failed read keeps
    the cached orgs, None with none."""
    global _ORGS
    now = time.monotonic()
    if _ORGS is None or now - _ORGS[0] >= ORGS_TTL_S:
        try:
            rows = await document_links.rests_on_namespaces(refused)
        except Exception as e:  # noqa: BLE001 — the pass goes on with the orgs it read last
            log.warning("%s: the orgs read failed: %s", WORKER, e)
            pass_context.note_failure(e, "targets")
            if _ORGS is None:
                return None
        else:
            _ORGS = (now, sorted({org for org, _ in rows}))
    return [org for org in _ORGS[1] if org not in refused]


async def _probes(
    orgs: Sequence[str],
) -> tuple[dict[str, dict[str, int]], dict[str, dict[str, datetime]]]:
    """Each org's link probes and the write marks of their namespaces, a few orgs at a
    time; an org whose reads fail is noted and left out of this pass's checks."""
    probes: dict[str, dict[str, int]] = {}
    write_marks: dict[str, dict[str, datetime]] = {}

    async def one(org: str) -> None:
        try:
            found = await document_links.link_probes(org)
            got = await namespace_write_marks.raised_marks(
                org, sorted(found), planes=DECISION_PLANES
            )
        except Exception as e:  # noqa: BLE001 — one org's failure must not stop the others
            log.warning("%s: %s probes failed: %s", WORKER, org, e)
            pass_context.note_failure(e, "probes")
            return
        probes[org], write_marks[org] = found, got

    for i in range(0, len(orgs), ORGS_AT_ONCE):
        await gather_or_cancel(*(one(org) for org in orgs[i : i + ORGS_AT_ONCE]))
    return probes, write_marks


async def check_namespace(
    org: str,
    ns: str,
    counts: Counter[str],
    refused: Collection[str] | None,
    *,
    mark: datetime | None,
    probe: int,
    low_water: int | None,
) -> None:
    """One target namespace's fresh changes: its retry keys, the lapses since its lapse
    cursor and the versions since its head cursor, planned under its lease. A quiet
    namespace moves its cursors with no statement; a namespace another holder keeps is
    left to it; a failure is noted and retried at the next pass."""
    if not org_registry.takes_work(org, refused):
        return
    target = (org, ns)
    held = _SEEN.get(target)
    seen = held.copy() if held is not None else _Seen()
    read_at = naive_utc_now() - timedelta(seconds=READ_SLACK_S)
    read_ns, until = _ns(read_at), to_naive_utc_second(read_at)
    lapse_due = seen.next_lapse is not None and seen.next_lapse < until
    if not (
        seen.head is None
        or seen.cut
        or seen.retry
        or lapse_due
        or mark != seen.mark
        or probe != seen.probe
    ):
        # Quiet: no memory or record insert landed since the last check, no edge into the
        # namespace was written or ended, no lapse came, and the last head read reached
        # its read time; never taken while `cut` is set, so `covered` never passes an
        # unread frontier.
        seen.covered, seen.lapse = read_ns, LapseCursor(until)
        _remember(target, seen)
        counts["namespaces_skipped_quiet"] += 1
        return
    set_worker_identity(WORKER, org=org, namespace=ns)
    try:
        async with leases.cluster_lease(f"{WORKER}:{org}:{ns}", ttl_s=NAMESPACE_LEASE_TTL_S):
            await _check(
                org, ns, seen, counts, read_at, mark=mark, probe=probe, low_water=low_water
            )
    except leases.LeaseBusy:
        return
    except Exception as e:  # noqa: BLE001 — one namespace's failure must not stop the others
        log.warning("%s: %s/%s failed: %s", WORKER, org, ns, e)
        pass_context.note_failure(e, "namespace")
        _failed(target)
        return
    _remember(target, seen)


async def _check(
    org: str,
    ns: str,
    seen: _Seen,
    counts: Counter[str],
    read_at: datetime,
    *,
    mark: datetime | None,
    probe: int,
    low_water: int | None,
) -> None:
    read_ns, until = _ns(read_at), to_naive_utc_second(read_at)
    if seen.head is None:  # a cold start
        floor = await _floor(org, ns, low_water)
        seen.head = ChangeCursor(read_ns - DELTA_OVERLAP_NS)
        seen.first = seen.covered = seen.head.version
        seen.backfill = (ChangeCursor(floor), seen.first) if 0 < floor < seen.first else None
        seen.lapse = LapseCursor(to_naive_utc_second(_time(min(floor or seen.first, seen.first))))
    # 1. Retry keys first, then the lapses since the lapse cursor, then the fresh versions:
    #    each takes what room is left; the backfill waits for phase 2.
    forced = dict(_oldest(seen.retry, CHANGED_MAX))
    waiting = {k: t for k, t in seen.retry.items() if k not in forced}
    assert seen.lapse is not None  # a cold start sets it, and every check moves it
    lapse = seen.lapse
    if (room := CHANGED_MAX - len(forced)) > 0:
        lapses = await decision_targets.lapsed_since(org, ns, lapse, until=until, limit=room)
    else:  # no room: the lapse read waits where it is, and keeps the namespace due
        lapses = DecisionLapses([], lapse, None)
    # Only a lapsed key an edge names takes planning room: the lapse read sees every
    # decision row of the namespace, most of which no document rests on.
    lapsed = [k for k, _ in lapses.keys]
    known = await document_links.linked_among(org, ns, lapsed) if lapsed else {}
    for k, t in lapses.keys:
        if known.get(k):
            forced.setdefault(k, _ns(t))
    head = None
    fresh: dict[str, int] = {}
    if (room := CHANGED_MAX - len(forced)) > 0:
        head = await decision_targets.changed_since(org, ns, seen.head, limit=room)
        fresh = {k: v for k, v in head.changes if k not in forced}
    # 2. Plan; what was not planned is retried first next pass.
    seen.retry = waiting | await _plan_changes(
        org, ns, forced, fresh, seen, read_at, counts, known=known
    )
    # 3. Move the cursors. A head read cut by its limit, or not made, keeps the namespace
    #    due (`cut`): no write need land for the versions past the frontier to be read.
    seen.cut = head is None or head.frontier is not None
    if head is not None:
        seen.head = head.frontier or ChangeCursor(read_ns - DELTA_OVERLAP_NS)
        seen.covered = head.frontier.version if head.frontier else read_ns
    seen.lapse = lapses.frontier or LapseCursor(until)
    seen.next_lapse = lapses.frontier.at if lapses.frontier else lapses.ahead
    seen.done = _trim(seen.done, older_than=seen.head.version)
    seen.mark, seen.probe = mark, probe
    behind = seen.cut or lapses.frontier is not None
    counts["namespaces"] += 1
    counts["namespaces_behind"] += bool(seen.retry) or behind
    counts["keys_lapsed"] += sum(1 for k in lapsed if known.get(k))
    late = [*seen.retry.values(), *([seen.covered] if seen.cut else [])]
    if late:
        lag = read_at - _time(max(min(late), seen.first))
        counts["oldest_unchecked_s"] = max(counts["oldest_unchecked_s"], int(lag.total_seconds()))


async def _floor(org: str, ns: str, low_water: int | None) -> int:
    """Where a cold start reads from, epoch ns: 10 minutes below the low-water mark, at
    least 1, else, on the worker's first pass, 10 minutes below the oldest live edge (0
    with none: no backfill). A mark of 0 or less is no mark."""
    if low_water is not None and low_water > 0:
        return max(1, low_water * 10**9 - DELTA_OVERLAP_NS)
    oldest = await document_links.oldest_live_version(org, ns)
    return max(0, oldest - DELTA_OVERLAP_NS) if oldest else 0


async def backfill_step(
    org: str, ns: str, counts: Counter[str], refused: Collection[str] | None
) -> None:
    """One read of the versions a cold start left before the head's first start, planned
    under the namespace's lease."""
    if not org_registry.takes_work(org, refused):
        return
    target = (org, ns)
    held = _SEEN.get(target)
    if held is None or held.backfill is None:
        return
    seen = held.copy()
    set_worker_identity(WORKER, org=org, namespace=ns)
    try:
        async with leases.cluster_lease(f"{WORKER}:{org}:{ns}", ttl_s=NAMESPACE_LEASE_TTL_S):
            read_at = naive_utc_now() - timedelta(seconds=READ_SLACK_S)
            cursor, until = held.backfill
            got = await decision_targets.changed_since(
                org, ns, cursor, limit=CHANGED_MAX, until=until
            )
            seen.retry |= await _plan_changes(org, ns, {}, dict(got.changes), seen, read_at, counts)
            seen.backfill = (got.frontier, until) if got.frontier else None
            counts["keys_backfilled"] += len(got.changes)
    except leases.LeaseBusy:
        return
    except Exception as e:  # noqa: BLE001 — one namespace's failure must not stop the others
        log.warning("%s: %s/%s backfill failed: %s", WORKER, org, ns, e)
        pass_context.note_failure(e, "namespace")
        _failed(target)
        return
    _remember(target, seen)


async def _plan_changes(
    org: str,
    ns: str,
    forced: Mapping[str, int],
    fresh: Mapping[str, int],
    seen: _Seen,
    read_at: datetime,
    counts: Counter[str],
    *,
    known: Mapping[str, int] | None = None,
) -> dict[str, int]:
    """Plan the keys of `forced` (retry and lapsed keys: a lapse moves no version) and of
    `fresh` (a delta read's) that an edge with a live row names; a fresh key only when its
    fingerprint or its live edges differ from what this process last planned it at.
    Record each planned key in `seen.done`; answer the keys not planned (lagging, busy)
    with their change versions. A key no live edge names is dropped and kept out of
    `done`, so the head's overlap reads it again once an edge has landed. `known`: the
    live edge counts the caller already read, not read again."""
    changed = {**fresh, **forced}
    known = known or {}
    rest = sorted(k for k in changed if k not in known)
    edges = {**known, **(await document_links.linked_among(org, ns, rest) if rest else {})}
    linked = [k for k in changed if edges.get(k)]
    states = await decision_targets.key_states(org, ns, linked, now=read_at) if linked else {}
    want = [
        k
        for k in linked
        if k in states
        and (k in forced or seen.done.get(k, ("", 0, 0))[:2] != (states[k].fingerprint, edges[k]))
    ]
    counts["keys_unchanged"] += len(linked) - len(want)
    want.sort(key=lambda k: (changed[k], k))
    lagging = {k for k in want if states[k].lagging}  # Postgres: ClickHouse trails a head
    busy = await _plan_keys(org, ns, [k for k in want if k not in lagging], states, read_at, counts)
    for k in set(want) - lagging - busy:
        seen.done[k] = (states[k].fingerprint, edges[k], changed[k])
    counts["keys_lagging"] += len(lagging)
    counts["keys_busy"] += len(busy)
    return {k: changed[k] for k in lagging | busy}


def _now(state: KeyState, ns: str) -> Now:
    return Now(
        exists=state.exists,
        live=state.live,
        ordinal=state.ordinal,
        claims=state.claims,
        outcome=state.outcome,
        success=state.success,
        departure=state.departure,
        successor=join_address(ns, state.successor_key) if state.successor_key else "",
        changed_at=state.changed_at,
        team_live=state.team_live,
        last_user_id=state.last_user_id,
    )


def _address(edge: LinkRow) -> str:
    return join_address(edge["target_namespace"], edge["target_uri"])


def _by_doc(edges: Sequence[LinkRow]) -> dict[DocKey, list[LinkRow]]:
    out: dict[DocKey, list[LinkRow]] = defaultdict(list)
    for e in edges:
        out[(e["namespace"], e["source_uri"])].append(e)
    return dict(out)


def _with_now(edges: Sequence[LinkRow], states: Mapping[str, Now]) -> list[tuple[EdgeFacts, Now]]:
    """The edges whose decision `states` holds (by address), each with it."""
    return [
        (document_links.facts(e), states[_address(e)])
        for e in edges
        if e["target_key"] and _address(e) in states
    ]


def _decision(found: Sequence[Mark]) -> Mark | None:
    """The open decision mark among a document's open marks."""
    return next((m for m in found if m.cause == CAUSE and m.open), None)


def _nows(ns: str, states: Mapping[str, KeyState]) -> dict[str, Now]:
    """address -> Now for the keys of `states` that are not lagging."""
    return {join_address(ns, k): _now(s, ns) for k, s in states.items() if not s.lagging}


async def _plan_keys(
    org: str,
    ns: str,
    keys: Sequence[str],
    states: Mapping[str, KeyState],
    read_at: datetime,
    counts: Counter[str],
    *,
    edges: Sequence[LinkRow] | None = None,
) -> set[str]:
    """Plan the documents resting on `keys` and write what changed; the keys with a
    document another claim held are returned. `edges`: the keys' live rests_on edges when
    the caller read them (the sweep's slice), else read here, every one: a key planned
    with some of its documents left out would be kept planned, and the rest never marked."""
    if not keys:
        return set()
    if edges is None:
        edges = await document_links.naming(
            org, [(ns, k) for k in keys], kind="rests_on", limit=None
        )
    wanted = set(keys)
    mine = [e for e in edges if e["target_namespace"] == ns and e["target_uri"] in wanted]
    counts["links_checked"] += len(mine)
    docs = _by_doc(mine)
    nows = _nows(ns, {k: states[k] for k in wanted if k in states})
    open_marks = await document_marks.open_of_documents(org, list(docs)) if docs else {}
    need = [
        d
        for d, es in docs.items()
        if not plan_document(
            d,
            _with_now(es, nows),
            _decision(open_marks.get(d, [])),
            org=org,
            at=read_at,
            checked_at=read_at,
        ).empty
    ]
    busy = await for_each_claimed_wave(org, need, _planner(org, nows, read_at, counts))
    return {e["target_uri"] for d in busy for e in docs.get(d, [])}


def _identity(rows: Sequence[Mapping[str, Any]]) -> DocIdentity | None:
    """The document identity the first of `rows` (edge or mark rows) carries."""
    return document_marks.identity_of(rows[0]) if rows else None


class _Held:
    """What a claimed wave reads again of its held documents."""

    def __init__(self, edges: list[LinkRow], rows: list[OpenMarkRow], live: Collection[DocKey]):
        self.edges = _by_doc(edges)
        self.open: dict[DocKey, OpenMarkRow] = {
            (r["namespace"], r["source_uri"]): r
            for r in rows
            if r["cause"] == CAUSE and r["tombstoned_at"] is None
        }
        self.live = live

    @classmethod
    async def read(cls, org: str, held: Sequence[DocKey]) -> _Held:
        edges = await document_links.of_documents(org, held, kinds=RESTS_ON)
        rows = await document_marks.open_rows_of_documents(org, held)
        heads = await link_targets.document_heads(org, held)
        return cls(edges, rows, set(heads))

    def mark(self, d: DocKey) -> Mark | None:
        row = self.open.get(d)
        return document_marks.mark_of(row) if row is not None else None

    def identity(self, d: DocKey) -> DocIdentity | None:
        row = self.open.get(d)
        return _identity([row] if row is not None else self.edges.get(d, []))


def _closed(before: Mark | None, after: Mark) -> int:
    return len(marks.closed_parts(before, after))


def _planner(
    org: str, nows: Mapping[str, Now], read_at: datetime, counts: Counter[str]
) -> Callable[[list[DocKey]], Awaitable[WavePlan]]:
    """The plan `for_each_claimed_wave` runs under the claims: the held documents' live
    rests_on edges, open marks and heads read again, each live document planned against
    `nows` for its edges whose decision they hold (others are untouched)."""

    async def plan(held: list[DocKey]) -> WavePlan:
        reads = await _Held.read(org, held)
        out = WavePlan()
        scrub: dict[DocKey, set[str]] = {}
        moved: set[DocKey] = set()
        for d in held:
            identity = reads.identity(d)
            if d not in reads.live or identity is None:
                continue  # a deleted document's write closed its marks
            current = reads.mark(d)
            p = plan_document(
                d,
                _with_now(reads.edges.get(d, []), nows),
                current,
                org=org,
                at=read_at,
                checked_at=read_at,
            )
            if p.empty:
                continue
            _edges_into(out, reads.edges.get(d, []), p.edges.writes, read_at)
            for before, after in p.moves():
                out.marks.add(org, identity, before=before, after=after, actor=marks.WORKER_ACTOR)
                moved.add(d)
            counts["marks_opened"] += p.opened
            counts["marks_updated"] += p.updated
            counts["parts_closed"] += p.closed
            if p.gone:
                scrub[d] = set(p.gone)
        if scrub:
            await _scrub_rows(out, org, scrub, moved)
        return out

    return plan


def _edges_into(
    plan: WavePlan, rows: Sequence[LinkRow], writes: Sequence[Any], at: datetime
) -> None:
    """The edge versions of `writes` (each `EdgeWrite` over one of `rows`) into `plan`."""
    by_id = {r["edge_id"]: r for r in rows}
    for w in writes:
        prior = by_id[w.prior.edge_id]
        fields = dict(w.fields) | {"actor": marks.WORKER_ACTOR}
        if w.end:
            fields["tombstoned_at"] = at
        plan.links.append(document_links.link_row(prior, **fields))


async def _scrub_rows(
    plan: WavePlan, org: str, gone: Mapping[DocKey, Collection[str]], moved: Collection[DocKey]
) -> None:
    """New versions of the held documents' `decision` episodes and open-marks rows, open
    or closed, that name an address of `gone`, with it rewritten to `erased:<i>`: one
    read of every episode naming one and one open-marks read for every document. The
    open row and the episode a document's transition writes (`moved`) are left to it; a
    tombstoned row keeps its tombstoned_at, so the purge removes it on time."""
    docs = sorted(gone)
    at = naive_utc_now()
    needles = [json.dumps(a) for a in sorted({a for found in gone.values() for a in found})]
    episodes = await document_marks.decision_episodes(org, docs, needles=needles)
    open_rows = await document_marks.decision_open_rows(org, docs)
    written = {
        (t.after.namespace, t.after.source_uri, t.after.mark_id) for t in plan.marks.transitions
    }
    for d, found in episodes.items():
        for episode in found:
            if (*d, str(episode["mark_id"])) in written:
                continue
            if (got := _scrubbed(org, episode, gone[d], at)) is not None:
                plan.episodes.append(document_marks.mark_row(*got))
    for state in open_rows:
        d = (state["namespace"], state["source_uri"])
        if d in moved and state["section_key"] == DOCUMENT_KEY:
            continue
        if (got := _scrubbed(org, state, gone[d], at)) is not None:
            plan.open_rows.append(
                document_marks.open_row(*got, tombstoned_at=state["tombstoned_at"])
            )


def _scrubbed(
    org: str, row: MarkRow | OpenMarkRow, gone: Collection[str], at: datetime
) -> tuple[Mark, DocRow] | None:
    """The mark of a stored row with the addresses of `gone` scrubbed, and the identity
    and version its new row takes; None when it names none of them."""
    mark = document_marks.mark_of(row)
    scrubbed = marks.scrub_addresses(mark, gone)
    if scrubbed is mark:
        return None
    w = DocRow(
        org,
        document_marks.identity_of(row),
        marks.WORKER_ACTOR,
        {},
        version_after(int(row["version"]), at),
    )
    return scrubbed, w


async def sweep_step(
    targets: Sequence[Target],
    sweep: dict[str, Any],
    counts: Counter[str],
    refused: Collection[str] | None,
    *,
    until: float,
    save: Callable[[], None] | None = None,
) -> None:
    """The rolling full sweep's share of this pass: from the cursor `sweep`, the next
    SWEEP_KEYS linked keys in target and key order, each namespace's slice planned under
    its lease; `save` stores the cursor after each slice. A cycle starts FULL_SWEEP_S
    after the last began."""
    if not targets:
        return
    if sweep.get("n") is None:
        began = sweep.get("b")
        if isinstance(began, int) and _now_s() - began < FULL_SWEEP_S:
            return
        sweep["n"], sweep["b"] = [0, _tag(targets[0]), ""], _now_s()
    n = sweep["n"]
    i, same = _position(targets, int(n[0]), str(n[1]))
    after = int(n[2], 16) if same and n[2] else 0
    budget = SWEEP_KEYS
    while budget > 0 and time.monotonic() < until:
        if i >= len(targets):
            sweep["n"], sweep["d"] = None, _now_s()
            break
        org, ns = targets[i]
        if not org_registry.takes_work(org, refused):
            i, after = i + 1, 0
            sweep["n"] = [i, _tag(targets[i]), ""] if i < len(targets) else None
            continue
        set_worker_identity(WORKER, org=org, namespace=ns)
        try:
            async with leases.cluster_lease(f"{WORKER}:{org}:{ns}", ttl_s=NAMESPACE_LEASE_TTL_S):
                read, last = await _sweep_slice(org, ns, after, budget, counts)
        except leases.LeaseBusy:
            break
        except Exception as e:  # noqa: BLE001 — one namespace's failure must not stop the others
            log.warning("%s: %s/%s sweep failed: %s", WORKER, org, ns, e)
            pass_context.note_failure(e, "namespace")
            _failed((org, ns))
            break
        if last is None:
            budget -= read
            i, after = i + 1, 0
            sweep["n"] = [i, _tag(targets[i]), ""] if i < len(targets) else None
        else:
            budget, after = 0, last
            sweep["n"] = [i, _tag(targets[i]), f"{last:016x}"]
        if sweep["n"] is None:
            sweep["d"] = _now_s()
        if save is not None:
            save()
        if sweep["n"] is None:
            break


async def _sweep_slice(
    org: str, ns: str, after: int, limit: int, counts: Counter[str]
) -> tuple[int, int | None]:
    """One namespace's slice of the sweep: the live edges of the next `limit` target keys
    after `after`, planned; lagging and busy keys join the namespace's retry keys at the
    read time. (keys read, the last target key read or None past the namespace's last)."""
    read_at = naive_utc_now() - timedelta(seconds=READ_SLACK_S)
    edges, last = await document_links.linked_slice(org, ns, after=after, limit=limit)
    keys = sorted({e["target_uri"] for e in edges})
    states = await decision_targets.key_states(org, ns, keys, now=read_at) if keys else {}
    lagging = {k for k, s in states.items() if s.lagging}
    plan = [k for k in keys if k in states and k not in lagging]
    busy = await _plan_keys(org, ns, plan, states, read_at, counts, edges=edges)
    if late := lagging | busy:
        held = _SEEN.get((org, ns))
        seen = held.copy() if held is not None else _Seen()
        for k in late:
            seen.retry.setdefault(k, _ns(read_at))
        _remember((org, ns), seen)
    counts["keys_swept"] += len(keys)
    return len({int(e["target_key"]) for e in edges}), last


async def settle_documents(org: str, docs: Sequence[DocKey]) -> int:
    """Close the decision parts of `docs` (the pages an erasure or a decision purge named)
    whose decision holds no row or whose edge an erasure deleted, `decision_gone`, plan
    their live edges as the pass does, and scrub every address whose decision holds no
    row from their decision mark rows, open or closed. Reads before it claims, so a
    document with nothing to settle costs no claim; a document another claim held is
    queued again. The parts closed."""
    wanted = sorted(set(docs))
    if not wanted:
        return 0
    read_at = naive_utc_now() - timedelta(seconds=READ_SLACK_S)
    # 1. Three batched reads without a claim.
    open_marks = await document_marks.open_of_documents(org, wanted)
    edges = _by_doc(await document_links.of_documents(org, wanted, kinds=RESTS_ON))
    episodes = await document_marks.decision_episodes(org, wanted)
    decided = {d: m for d in wanted if (m := _decision(open_marks.get(d, []))) is not None}
    active = [d for d in wanted if d in decided or d in edges or d in episodes]
    if not active:
        return 0
    # 2. The states of every address they name, once per namespace.
    named = {d: _named(decided.get(d), edges.get(d, []), episodes.get(d, [])) for d in active}
    states = await _address_states(org, set().union(*named.values()), read_at)
    gone = {a for a, s in states.items() if not s.exists}
    nows = {a: _now(s, split_address(a)[0]) for a, s in states.items() if not s.lagging}
    # 3. The documents a write is owed for.
    need = [
        d
        for d in active
        if _owed(d, decided.get(d), edges.get(d, []), named[d], gone, nows, org, read_at)
    ]
    closed = Counter[str]()
    settler = _settler(org, named, gone, nows, read_at, closed)
    busy = await for_each_claimed_wave(org, need, settler)
    # 5. A document another claim held is settled by the next pass of the reconcile.
    if busy:
        from server.knowledge.app import anchor_reconcile

        await anchor_reconcile.focus(org, documents=busy, live_only=True, settle=True)
    return closed["parts"]


def _named(mark: Mark | None, edges: Sequence[LinkRow], episodes: Sequence[MarkRow]) -> set[str]:
    """The decision addresses a document's open decision mark, live edges and decision
    episodes name."""
    out = {_address(e) for e in edges if e["target_key"]}
    if mark is not None:
        out |= addresses_in(mark.parts)
    for r in episodes:
        out |= addresses_in(marks.decode_parts(str(r["parts"])))
    return out


async def _address_states(
    org: str, addresses: Collection[str], read_at: datetime
) -> dict[str, KeyState]:
    """address -> its decision's state, one `key_states` read per namespace."""
    by_ns: dict[str, list[str]] = defaultdict(list)
    for a in sorted(addresses):
        ns, key = split_address(a)
        by_ns[ns].append(key)
    out: dict[str, KeyState] = {}
    for ns, keys in sorted(by_ns.items()):
        found = await decision_targets.key_states(org, ns, keys, now=read_at)
        out |= {join_address(ns, k): s for k, s in found.items()}
    return out


def _owed(
    d: DocKey,
    mark: Mark | None,
    edges: Sequence[LinkRow],
    named: Collection[str],
    gone: Collection[str],
    nows: Mapping[str, Now],
    org: str,
    read_at: datetime,
) -> bool:
    """Whether a settle owes `d` a write: an open decision part with no live edge, an
    address it names whose decision holds no row, or a live edge whose plan writes."""
    live = {_address(e) for e in edges if e["target_key"]}
    if mark is not None and any(p["key"] not in live for p in marks.open_parts(mark)):
        return True
    if set(named) & set(gone):
        return True
    planned = plan_document(
        d, _with_now(edges, nows), mark, org=org, at=read_at, checked_at=read_at
    )
    return not planned.empty


def _settler(
    org: str,
    named: Mapping[DocKey, Collection[str]],
    gone: Collection[str],
    nows: Mapping[str, Now],
    read_at: datetime,
    closed: Counter[str],
) -> Callable[[list[DocKey]], Awaitable[WavePlan]]:
    """The settle's plan under the claims: per live held document, every open decision
    part with no live edge closed `decision_gone`, the live edges planned against `nows`,
    and the addresses of `gone` scrubbed from every decision mark row of a document that
    names one (`named`: what the reads before the claim found)."""
    close = Close("decision_gone", marks.WORKER_ACTOR, "worker", "worker", read_at)

    async def plan(held: list[DocKey]) -> WavePlan:
        reads = await _Held.read(org, held)
        out = WavePlan()
        scrub: dict[DocKey, set[str]] = {}
        moved: set[DocKey] = set()
        for d in held:
            if d not in reads.live:
                continue  # a deleted document's write closed its marks
            current = reads.mark(d)
            live_edges = reads.edges.get(d, [])
            live = {_address(e) for e in live_edges if e["target_key"]}
            moves: list[Move] = []
            after = current
            if current is not None:
                orphans = [p["key"] for p in marks.open_parts(current) if p["key"] not in live]
                if orphans and (shut := marks.close_parts(current, orphans, close)) is not None:
                    closed["parts"] += _closed(current, shut)
                    moves.append((current, shut))
                    after = shut
            p = plan_document(
                d, _with_now(live_edges, nows), after, org=org, at=read_at, checked_at=read_at
            )
            closed["parts"] += p.closed
            _edges_into(out, live_edges, p.edges.writes, read_at)
            if p.mark is not None:
                if moves and p.mark[0] is after:
                    moves[-1] = (current, p.mark[1])  # the same version, one more change
                else:
                    moves.append(p.mark)
                after = p.mark[1]
            here = (set(named.get(d, ())) | _named(current, live_edges, []) | p.gone) & set(gone)
            if here:
                scrub[d] = here
                if (last := scrub_move(after, here)) is not None:
                    moves.append(last)
            # a move comes from an open mark or a live edge, which carry the identity
            if moves and (identity := reads.identity(d)) is not None:
                for before, version in moves:
                    out.marks.add(
                        org, identity, before=before, after=version, actor=marks.WORKER_ACTOR
                    )
                moved.add(d)
        if scrub:
            await _scrub_rows(out, org, scrub, moved)
        return out

    return plan
