"""Watch a cell under load and judge the bound its scan slots put on each org's ClickHouse
work. The checks, their pass lines and how to run them under load are in
docs/operations/cell-administration.md#check-a-cells-scan-slots-under-load.

    uv run python -P -m scripts.gates.scan_slots_check --org <org> --org <org> --minutes 10

Exit codes: 0 every check passed or was recorded, 1 a check failed or the settings bound no
org's threads, 2 a check could not be measured: nothing to judge in the window, a read that
failed, or a deployment that is not under the Postgres authority.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import sys
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Any, NamedTuple

if (_ROOT := str(Path(__file__).resolve().parents[2])) not in sys.path:  # run as a file
    sys.path.insert(0, _ROOT)

from scripts.gates.cell_reads import (
    EXIT,
    FAIL,
    PASS,
    RECORDED,
    UNMEASURED,
    Check,
    ClusterReads,
    worst,
)
from server.core import pg, pg_profile, scan_slots, settings_overrides
from server.settings import settings

CHECK_CPU = "(a) each org's ClickHouse CPU"
CHECK_THREADS = "(b) each org's threads"
CHECK_POOL = "(c) pool rows held"
CHECK_PIN = "(d) the pin and the permits"
CHECK_SHAPES = "(e) the CPU a held slot-second, by shape"

# The log_comment of every statement the tool sends.
TAG = "gate.scan_slots_check"
SAMPLE_S = 1.0  # not a setting: one sample a second
BUCKET_S = 10  # not a setting: the CPU is judged over every 10 s
# Every statement that ran in the window ends inside its hold and is logged before the log
# is read (the log flushes every 7.5 s by default).
LOG_WAIT_S = scan_slots.HOLD_S + 20  # not a setting: the wait before the log is read
STATEMENT_MS = 5000  # not a setting: a bound on each Postgres read of the watch
# The most orgs or shapes one check lists.
SHOWN = 10

_sleep = asyncio.sleep  # the waits of the run; a test replaces it without patching asyncio

# A statement of an org carries the quota key `<org>:<subject>`, or `<org>:` for a read the
# org's callers share (server/auth/context.py); the tool's own statements carry none.
_ORG = "splitByChar(':', quota_key)[1]"
_SUBJECT = "substring(quota_key, position(quota_key, ':') + 1)"
_OF_AN_ORG = "position(quota_key, ':') > 1"
# A statement of an org `--org` names, or of any org when it names none.
_OF_THE_ORGS = f"(empty({{orgs:Array(String)}}) OR has({{orgs:Array(String)}}, {_ORG}))"
# A statement of a request has an initial query id `<request>:<n>:<nonce>`
# (server/core/ch_request_cost.py). Private work and work outside a request name none.
_NAMED = "position(initial_query_id, ':') > 0"
_REQUEST = f"if({_NAMED}, splitByChar(':', initial_query_id)[1], '')"
_CPU_S = "(ProfileEvents['UserTimeMicroseconds'] + ProfileEvents['SystemTimeMicroseconds']) / 1e6"
_STARTED = "toUnixTimestamp64Micro(query_start_time_microseconds) / 1e6"
_ENDED = "toUnixTimestamp64Micro(event_time_microseconds) / 1e6"
_FINISHED = "type IN ('QueryFinish', 'ExceptionWhileProcessing')"
_SINCE_START = (
    "event_date >= toDate(toDateTime({start_s:UInt32})) "
    "AND event_time >= toDateTime({start_s:UInt32})"
)
# The statements that ran in the window, and those that ended in it.
_RAN = f"{_SINCE_START} AND query_start_time <= toDateTime({{end_s:UInt32}}) AND {_FINISHED}"
_ENDED_IN = f"{_SINCE_START} AND event_time <= toDateTime({{end_s:UInt32}}) AND {_FINISHED}"


def _ends_with_mark(comment: str) -> str:
    """Whether the last word of `comment` is the mark: a counted statement's."""
    return f"splitByChar(' ', {comment})[-1] = {{mark:String}}"


_COUNTED = _ends_with_mark("log_comment")  # in system.query_log
_COUNTED_NOW = _ends_with_mark("Settings['log_comment']")  # in system.processes

# ClickHouse's clock, which the log windows are read by.
CLOCK_SQL = "SELECT toUnixTimestamp64Milli(now64(3)) / 1000 AS now_s"
# Each statement of an org running now, on each replica it runs on: a secondary query names
# its request's statement by `initial_query_id`.
RUNNING_SQL = (
    f"SELECT {_ORG} AS org, {_REQUEST} AS request, "
    "initial_query_id AS statement, is_initial_query AS initial, "
    "toUInt64OrZero(Settings['max_threads']) AS threads, "
    f"{_COUNTED_NOW} AS counted "
    f"FROM system.processes WHERE {_OF_AN_ORG}"
)
# Each org's CPU in each whole 10 s of the window, each statement's spread evenly over the
# time it ran.
ORG_CPU_SQL = (
    "SELECT org, toUInt32(n * {bucket:UInt32}) AS at, "
    "sum(if(e > s, cpu * (least(e, toFloat64(at) + {bucket:UInt32}) - "
    "greatest(s, toFloat64(at))) / (e - s), cpu)) AS cpu_s "
    "FROM (SELECT org, s, e, cpu, arrayJoin(range(toUInt32(floor(s / {bucket:UInt32})), "
    "toUInt32(floor(e / {bucket:UInt32})) + 1)) AS n "
    f"FROM (SELECT {_ORG} AS org, {_STARTED} AS s, greatest({_ENDED}, s) AS e, "
    f"{_CPU_S} AS cpu FROM system.query_log WHERE {_RAN} AND {_OF_AN_ORG})) "
    "WHERE at >= {start_s:UInt32} AND at + {bucket:UInt32} <= {end_s:UInt32} "
    "GROUP BY org, at"
)
# The counted statements that ended in the window on every replica, by the max_threads each
# carried, and those of them that name no request.
PINS_SQL = (
    "SELECT toUInt64OrZero(Settings['max_threads']) AS threads, count() AS statements, "
    f"countIf(NOT {_NAMED}) AS unnamed "
    f"FROM system.query_log WHERE {_ENDED_IN} AND {_COUNTED} GROUP BY threads"
)
# Each request's counted statements of the window, by operation and caller: their CPU on
# every replica, and the time the request held its slot, the union of each statement's run
# and the linger after it.
SHAPES_SQL = (
    "SELECT op, subject, count() AS requests, sum(held_s) AS held_s, sum(cpu_s) AS cpu_s "
    "FROM (SELECT splitByChar(':', initial_query_id)[1] AS request, "
    "anyIf(splitByChar(' ', log_comment)[1], is_initial_query = 1) AS op, "
    f"any({_SUBJECT}) AS subject, sum({_CPU_S}) AS cpu_s, "
    f"intervalLengthSumIf({_STARTED}, {_ENDED} + {{linger_s:Float64}}, is_initial_query = 1) "
    f"AS held_s FROM system.query_log WHERE {_ENDED_IN} AND {_COUNTED} AND {_OF_AN_ORG} "
    f"AND {_NAMED} AND {_OF_THE_ORGS} "
    "GROUP BY request) GROUP BY op, subject ORDER BY held_s DESC LIMIT {shown:UInt32}"
)
# Each caller's counted statements of the window that name no request, each counted once,
# and their CPU on every replica: private work, such as a search over mirrored sources, or
# work outside a request. The shapes above leave them out.
UNNAMED_SQL = (
    f"SELECT {_SUBJECT} AS subject, countIf(is_initial_query = 1) AS statements, "
    f"sum({_CPU_S}) AS cpu_s FROM system.query_log WHERE {_ENDED_IN} AND {_COUNTED} "
    f"AND {_OF_AN_ORG} AND NOT {_NAMED} AND {_OF_THE_ORGS} GROUP BY subject"
)
STATEMENTS = (CLOCK_SQL, RUNNING_SQL, ORG_CPU_SQL, PINS_SQL, SHAPES_SQL, UNNAMED_SQL)
# The pool rows held now in Postgres, by the org holding each.
POOL_HELD_SQL = (
    "SELECT holder_org, count(*) AS held FROM loom.org_scan_slots "
    "WHERE org = $1 AND held_until > clock_timestamp() GROUP BY holder_org"
)


class Bounds(NamedTuple):
    """The slot settings the cell serves."""

    own: int
    pool: int
    permits: int
    pin: int
    linger_s: float

    @classmethod
    def in_force(cls) -> Bounds:
        return cls(
            own=int(settings.memory_search_org_vector_slots),
            pool=int(settings.memory_search_cell_pool_slots),
            permits=int(settings.memory_search_slot_statements),
            pin=int(settings.memory_search_scan_max_threads),
            linger_s=int(settings.memory_search_slot_linger_ms) / 1000,
        )

    def threads(self, slots: int) -> int:
        return slots * self.permits * self.pin

    @property
    def org_threads(self) -> int:
        return self.threads(self.own + self.pool)

    def unbounded(self) -> str:
        """Why the settings bound no org's threads; '' when they do."""
        if self.own <= 0:
            return "LOOM_MEMORY_SEARCH_ORG_VECTOR_SLOTS is 0, so no statement is counted"
        if self.permits <= 0 or self.pin <= 0:
            return (
                "LOOM_MEMORY_SEARCH_SLOT_STATEMENTS and LOOM_MEMORY_SEARCH_SCAN_MAX_THREADS "
                "must both be above 0 to bound an org's threads"
            )
        return ""

    def describe(self) -> str:
        return (
            f"slots: {self.own} of an org's own and a pool of {self.pool}, each running "
            f"{self.permits} statements of {self.pin} threads, a linger of "
            f"{self.linger_s * 1000:.0f} ms: at most {self.org_threads:,} threads an org, "
            f"{self.threads(self.pool):,} for the orgs past their own slots together"
        )


class Running(NamedTuple):
    """A statement of an org running on one replica in one sample."""

    org: str
    # '' for a statement that names no request
    request: str
    # Its initial query's id: one statement on each replica it runs on.
    statement: str
    initial: bool
    threads: int
    counted: bool


class Sample(NamedTuple):
    running: list[Running]
    # The pool rows held, by the org holding each.
    pool: dict[str, int]


class Watched(NamedTuple):
    samples: list[Sample]
    # Why the sampling stopped before its minutes; '' when it did not.
    error: str = ""


class Ended(NamedTuple):
    """The counted statements that ended in the window."""

    # on every replica, by the max_threads each carried
    threads: dict[int, int]
    # those that name no request
    unnamed: int = 0


class OrgSeconds(NamedTuple):
    """An org's CPU in the 10 s from `at` (Unix seconds)."""

    org: str
    at: int
    cpu_s: float


class Shape(NamedTuple):
    op: str
    subject: str
    requests: int
    held_s: float
    cpu_s: float


class Unnamed(NamedTuple):
    """A caller's counted statements that name no request."""

    statements: int
    cpu_s: float


def _utc(at: float) -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime(at))


def _judged(seen: Collection[str], orgs: Collection[str]) -> list[str]:
    return sorted(orgs) if orgs else sorted(seen)


def _counted(n: int) -> str:
    return f"{n:,} counted statement" + ("" if n == 1 else "s")


def _verdict(name: str, lines: list[str], *, failed: bool, measured: bool, error: str) -> Check:
    """A check of sampled figures: a failure stands on the samples taken, a pass needs the
    whole watch."""
    if error:
        lines = [*lines, f"sampling stopped early: {error}"]
    if failed:
        return Check(name, FAIL, lines)
    return Check(name, PASS if measured and not error else UNMEASURED, lines)


# (a)


def check_cpu(rows: Sequence[OrgSeconds], bounds: Bounds, orgs: Collection[str]) -> Check:
    """Each judged org's CPU in every whole 10 s of the window within its threads."""
    peaks: dict[str, OrgSeconds] = {}
    for r in rows:
        if r.org not in peaks or r.cpu_s > peaks[r.org].cpu_s:
            peaks[r.org] = r
    judged = _judged(peaks, orgs)
    limit = bounds.org_threads
    lines = [
        f"orgs judged {len(judged):,}; pass line: each at most {limit:,} busy vCPU over "
        f"every {BUCKET_S} s"
    ]
    found = sorted((peaks[o] for o in judged if o in peaks), key=lambda r: -r.cpu_s)
    lines += [
        f"{r.org}: at most {r.cpu_s / BUCKET_S:,.1f} busy vCPU, in the {BUCKET_S} s from "
        f"{_utc(r.at)}"
        for r in found[:SHOWN]
    ]
    missing = [o for o in judged if o not in peaks]
    if missing:
        lines.append(f"no statement in the window: {', '.join(missing)}")
    if any(r.cpu_s / BUCKET_S > limit for r in found):
        return Check(CHECK_CPU, FAIL, lines)
    return Check(CHECK_CPU, PASS if found and not missing else UNMEASURED, lines)


# (b)


class _OrgPeak(NamedTuple):
    threads: int
    counted: int
    other: int


def check_threads(watched: Watched, bounds: Bounds, orgs: Collection[str]) -> Check:
    """Each judged org's counted statements' threads at once within its threads."""
    peaks: dict[str, _OrgPeak] = {}
    for sample in watched.samples:
        threads: dict[str, int] = defaultdict(int)
        counted: dict[str, set[str]] = defaultdict(set)
        other: dict[str, set[str]] = defaultdict(set)
        for r in sample.running:
            if r.counted:
                threads[r.org] += r.threads
                counted[r.org].add(r.statement)
            else:
                other[r.org].add(r.statement)
        for org, n in threads.items():
            if org not in peaks or n > peaks[org].threads:
                peaks[org] = _OrgPeak(n, len(counted[org]), len(other[org]))
    judged = _judged(peaks, orgs)
    limit = bounds.org_threads
    lines = [
        f"samples {len(watched.samples):,}, one a second; pass line: each org's counted "
        f"statements at most {limit:,} threads at once"
    ]
    found = sorted(((o, peaks[o]) for o in judged if o in peaks), key=lambda p: -p[1].threads)
    lines += [
        f"{org}: at most {p.threads:,} threads in {_counted(p.counted)} at once "
        f"({p.other:,} uncounted beside)"
        for org, p in found[:SHOWN]
    ]
    missing = [o for o in judged if o not in peaks]
    if missing:
        lines.append(f"no counted statement sampled: {', '.join(missing)}")
    return _verdict(
        CHECK_THREADS,
        lines,
        failed=any(p.threads > limit for _, p in found),
        measured=bool(found) and not missing,
        error=watched.error,
    )


# (c)


def check_pool(watched: Watched, bounds: Bounds) -> Check:
    """The pool rows held at once within the pool."""
    held = [sum(s.pool.values()) for s in watched.samples]
    peak = max(held, default=0)
    lines = [
        f"pool rows held at most {peak:,} of {bounds.pool:,}; pass line: at most "
        f"{bounds.pool:,}, so the orgs past their own slots run at most "
        f"{bounds.threads(bounds.pool):,} threads together"
    ]
    if peak:
        holders = watched.samples[held.index(peak)].pool
        listed = sorted(holders.items(), key=lambda h: -h[1])[:SHOWN]
        lines.append("held at the peak by " + ", ".join(f"{o} {n:,}" for o, n in listed))
    elif bounds.pool:
        lines.append("no pool row held: the load never reached the pool")
    return _verdict(
        CHECK_POOL,
        lines,
        failed=peak > bounds.pool,
        measured=bool(held) and (peak > 0 or bounds.pool == 0),
        error=watched.error,
    )


# (d)


def _at(threads: int) -> str:
    return "unpinned" if threads == 0 else f"at {threads}"


def check_pin(ended: Ended, watched: Watched, bounds: Bounds) -> Check:
    """Every counted statement at most at the pin, and at most the permits of one request's
    counted statements running at once."""
    counted = sum(ended.threads.values())
    off = {t: n for t, n in ended.threads.items() if t == 0 or t > bounds.pin}
    most, request = 0, ""
    for sample in watched.samples:
        statements: dict[str, set[str]] = defaultdict(set)
        for r in sample.running:
            if r.counted and r.initial and r.request:
                statements[r.request].add(r.statement)
        for rid, running in statements.items():
            if len(running) > most:
                most, request = len(running), rid
    lines = [
        f"counted statements that ended in the window, each counted once on each replica "
        f"that ran it: {counted:,}; unpinned or above {bounds.pin} threads: "
        f"{sum(off.values()):,}" + "".join(f"; {n:,} {_at(t)}" for t, n in sorted(off.items())),
        f"most counted statements of one request running at once {most:,}"
        + (f" (request {request})" if request else ""),
    ]
    if ended.unnamed:
        lines.append(
            f"{ended.unnamed:,} of them name no request (private work, or work outside a "
            "request), so their permits are not judged"
        )
    lines.append(
        f"pass line: every counted statement pinned, at max_threads {bounds.pin} or below, "
        f"and at most {bounds.permits} of one request running at once"
    )
    return _verdict(
        CHECK_PIN,
        lines,
        failed=bool(off) or most > bounds.permits,
        measured=counted > 0 and most > 0,
        error=watched.error,
    )


# (e)


def _no_request(u: Unnamed) -> str:
    return f"{_counted(u.statements)} with no request id took {u.cpu_s:,.1f} CPU-s"


def record_shapes(shapes: Sequence[Shape], unnamed: Mapping[str, Unnamed]) -> Check:
    """The CPU a held slot-second of each shape, recorded. A shape of a caller with counted
    statements that name no request is not: its requests' figures miss them, so the
    caller's statements and their CPU are given instead."""
    lines = []
    flagged: set[str] = set()
    for s in shapes:
        if s.held_s <= 0:
            continue
        caller = f"{s.op} as {s.subject or '(the org)'}"
        if u := unnamed.get(s.subject):
            flagged.add(s.subject)
            lines.append(f"{caller}: not recorded, the caller's {_no_request(u)}")
            continue
        lines.append(
            f"{caller}: {s.requests:,} requests held {s.held_s:,.1f} slot-s and took "
            f"{s.cpu_s:,.1f} CPU-s, {s.cpu_s / s.held_s:.2f} CPU a held slot-second"
        )
    # A caller no shape above names, such as one whose counted work all ran as private work,
    # gets a line of its own.
    rest = sorted(
        ((who, u) for who, u in unnamed.items() if who not in flagged), key=lambda c: -c[1].cpu_s
    )
    lines += [f"{who or '(the org)'}: {_no_request(u)}" for who, u in rest[:SHOWN]]
    if unnamed:
        lines.append(
            "a statement with no request id is private work, such as a search over mirrored "
            "sources, or work outside a request; a shape of its caller would miss its CPU, so "
            "no such shape is recorded"
        )
    return Check(CHECK_SHAPES, RECORDED, lines or ["no counted request in the window"])


# The reads


def window_params(start_s: float, end_s: float) -> dict[str, Any]:
    """The parameters of a log read over the window, in whole seconds that cover it."""
    return {"start_s": math.floor(start_s), "end_s": math.ceil(end_s), "mark": scan_slots.MARK}


class Cell(ClusterReads):
    """The ClickHouse statements, over a raw client."""

    def __init__(self, ch: Any, *, cluster: str) -> None:
        super().__init__(ch, cluster=cluster, tag=TAG)

    # The reads the server's settings and authority readers call on a client, so the run
    # reads those on this connection; an unknown keyword is refused, not dropped.
    async def query_all(
        self, sql: str, params: Mapping[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        return self.rows(sql, params)

    async def query_one(
        self, sql: str, params: Mapping[str, Any] | None = None
    ) -> dict[str, Any] | None:
        rows = self.rows(sql, params)
        return rows[0] if rows else None

    def now_s(self) -> float:
        return float(self.rows(CLOCK_SQL)[0]["now_s"])

    def running(self) -> list[Running]:
        return [
            Running(
                str(r["org"]),
                str(r["request"]),
                str(r["statement"]),
                bool(r["initial"]),
                int(r["threads"]),
                bool(r["counted"]),
            )
            for r in self.rows(RUNNING_SQL, {"mark": scan_slots.MARK})
        ]

    def org_cpu(self, start_s: float, end_s: float) -> list[OrgSeconds]:
        params = {**window_params(start_s, end_s), "bucket": BUCKET_S}
        return [
            OrgSeconds(str(r["org"]), int(r["at"]), float(r["cpu_s"]))
            for r in self.rows(ORG_CPU_SQL, params)
        ]

    def ended(self, start_s: float, end_s: float) -> Ended:
        rows = self.rows(PINS_SQL, window_params(start_s, end_s))
        return Ended(
            {int(r["threads"]): int(r["statements"]) for r in rows},
            sum(int(r["unnamed"]) for r in rows),
        )

    def shapes(
        self, start_s: float, end_s: float, *, linger_s: float, orgs: Collection[str]
    ) -> list[Shape]:
        params = {
            **window_params(start_s, end_s),
            "linger_s": linger_s,
            "orgs": sorted(orgs),
            "shown": SHOWN,
        }
        return [
            Shape(
                str(r["op"]),
                str(r["subject"]),
                int(r["requests"]),
                float(r["held_s"]),
                float(r["cpu_s"]),
            )
            for r in self.rows(SHAPES_SQL, params)
        ]

    def unnamed(self, start_s: float, end_s: float, *, orgs: Collection[str]) -> dict[str, Unnamed]:
        params = {**window_params(start_s, end_s), "orgs": sorted(orgs)}
        return {
            str(r["subject"]): Unnamed(int(r["statements"]), float(r["cpu_s"]))
            for r in self.rows(UNNAMED_SQL, params)
        }


async def pool_held(conn: Any) -> dict[str, int]:
    rows = await conn.fetch(POOL_HELD_SQL, scan_slots.POOL)
    return {str(r["holder_org"]): int(r["held"]) for r in rows}


async def watch(
    cell: Cell, read_pool: Callable[[], Awaitable[dict[str, int]]], *, samples: int
) -> Watched:
    """`samples` samples of the statements running and the pool rows held, one a second;
    a read that fails ends the watch with the samples taken."""
    taken: list[Sample] = []
    for n in range(samples):
        if n:
            await _sleep(SAMPLE_S)
        try:
            taken.append(Sample(cell.running(), await read_pool()))
        except Exception as e:  # noqa: BLE001 — the samples taken are judged, and pass no check
            return Watched(taken, f"{type(e).__name__}: {e}")
    return Watched(taken)


async def run(cell: Cell, *, minutes: int, orgs: Collection[str]) -> int:
    # The slot settings the cell serves, its live overrides included; a Postgres of another
    # deployment than this ClickHouse's is refused.
    await settings_overrides.refresh(ch=cell)  # type: ignore[arg-type]  # reads only: no execute
    await pg_profile.check_configured(cell)
    bounds = Bounds.in_force()
    print(bounds.describe(), flush=True)
    if why := bounds.unbounded():
        print(f"verdict {FAIL}: {why}", flush=True)
        return EXIT[FAIL]
    start_s = cell.now_s()
    async with pg.dedicated(statement_timeout_ms=STATEMENT_MS) as conn:
        watched = await watch(cell, lambda: pool_held(conn), samples=int(minutes * 60 / SAMPLE_S))
    end_s = cell.now_s()
    print(
        f"window {_utc(start_s)} to {_utc(end_s)}; the log is read in {LOG_WAIT_S:.0f} s",
        flush=True,
    )
    await _sleep(LOG_WAIT_S)
    steps: list[tuple[str, Callable[[], Check]]] = [
        (CHECK_CPU, lambda: check_cpu(cell.org_cpu(start_s, end_s), bounds, orgs)),
        (CHECK_THREADS, lambda: check_threads(watched, bounds, orgs)),
        (CHECK_POOL, lambda: check_pool(watched, bounds)),
        (CHECK_PIN, lambda: check_pin(cell.ended(start_s, end_s), watched, bounds)),
        (
            CHECK_SHAPES,
            lambda: record_shapes(
                cell.shapes(start_s, end_s, linger_s=bounds.linger_s, orgs=orgs),
                cell.unnamed(start_s, end_s, orgs=orgs),
            ),
        ),
    ]
    verdicts = []
    for name, step in steps:
        try:
            check = step()
        except Exception as e:  # noqa: BLE001 — a read that fails leaves its check unmeasured, never passed
            check = Check(name, UNMEASURED, [f"could not read: {type(e).__name__}: {e}"])
        print(check.render(), flush=True)
        verdicts.append(check.verdict)
    verdict = worst(verdicts)
    print(f"verdict {verdict}", flush=True)
    return EXIT[verdict]


def _minutes(value: str) -> int:
    minutes = int(value)
    if not 1 <= minutes <= 60:
        raise argparse.ArgumentTypeError("--minutes takes 1 to 60")
    return minutes


def parse(argv: list[str] | None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        prog="scan_slots_check",
        description="Check the bound a cell's scan slots put on each org, under load.",
    )
    p.add_argument(
        "--org",
        action="append",
        default=[],
        help="an org whose CPU and threads are judged (repeat it); every org by default",
    )
    # not a setting: how long the run watches the cell
    p.add_argument("--minutes", type=_minutes, default=10, help="minutes to watch (1-60)")
    args = p.parse_args(argv)
    if any(not org for org in args.org):
        p.error("--org takes an org id")
    return args


def main(argv: list[str] | None = None, ch: Any = None) -> int:
    args = parse(argv)
    if not pg.enabled():
        print(
            "ERROR: scan slots are counted across a cell only under the Postgres authority "
            "(LOOM_STORAGE_AUTHORITY=postgres)",
            flush=True,
        )
        return EXIT[UNMEASURED]
    try:
        if ch is None:
            from server.core.schema import migrate

            ch = migrate.client()
        cell = Cell(ch, cluster=settings.ch_cluster)
        return asyncio.run(run(cell, minutes=args.minutes, orgs=args.org))
    except Exception as e:  # noqa: BLE001 — a refused connection or setup read is "could not measure"
        print(f"ERROR: {type(e).__name__}: {e}", flush=True)
        return EXIT[UNMEASURED]


if __name__ == "__main__":
    sys.exit(main())
