"""scripts/gates/scan_slots_check.py: the read-only check of the bound a cell's scan slots
put on each org under load. Each named check is judged over recorded query_log, processes
and pool rows, passing and failing its pass line; the statements run on clickhouse-local
over recorded log rows; the run prints every figure with its pass line and exits by the
worst verdict."""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from scripts.gates import scan_slots_check as ssc
from scripts.gates.cell_reads import on_every_replica
from server.core import pg, pg_profile, scan_slots, settings_overrides
from server.settings import settings
from tests.unit import clickhouse_local

# The cell values: 8 own slots and a pool of 30, each 2 statements of 2 threads.
BOUNDS = ssc.Bounds(own=8, pool=30, permits=2, pin=2, linger_s=0.025)
T0 = 1_800_000_000


def running(
    org: str = "acme",
    request: str = "r1",
    statement: str = "",
    *,
    initial: bool = True,
    threads: int = 2,
    counted: bool = True,
) -> ssc.Running:
    return ssc.Running(org, request, statement or f"{request}:1:n", initial, threads, counted)


def sample(*rows: ssc.Running, pool: dict[str, int] | None = None) -> ssc.Sample:
    return ssc.Sample(list(rows), pool or {})


def test_the_cell_values_bound_an_org_to_152_threads_and_the_pool_to_120() -> None:
    assert BOUNDS.org_threads == 152
    assert BOUNDS.threads(BOUNDS.pool) == 120
    assert BOUNDS.unbounded() == ""
    assert "at most 152 threads an org, 120 for the orgs past" in BOUNDS.describe()


@pytest.mark.parametrize(
    ("changed", "named"),
    [
        ({"own": 0}, "LOOM_MEMORY_SEARCH_ORG_VECTOR_SLOTS"),
        ({"permits": 0}, "LOOM_MEMORY_SEARCH_SLOT_STATEMENTS"),
        ({"pin": 0}, "LOOM_MEMORY_SEARCH_SCAN_MAX_THREADS"),
    ],
)
def test_settings_that_bound_no_org_say_which(changed: dict[str, int], named: str) -> None:
    assert named in BOUNDS._replace(**changed).unbounded()


# (a) each org's ClickHouse CPU


def test_each_orgs_cpu_within_its_threads_passes() -> None:
    rows = [
        ssc.OrgSeconds("acme", T0, 1520.0),  # 152 busy vCPU
        ssc.OrgSeconds("acme", T0 + 10, 300.0),
        ssc.OrgSeconds("beta", T0, 40.0),
    ]
    check = ssc.check_cpu(rows, BOUNDS, [])
    assert check.verdict == ssc.PASS
    assert check.lines[0] == "orgs judged 2; pass line: each at most 152 busy vCPU over every 10 s"
    assert check.lines[1].startswith("acme: at most 152.0 busy vCPU, in the 10 s from 2027-")


def test_an_org_past_its_threads_in_any_10_s_fails() -> None:
    rows = [ssc.OrgSeconds("acme", T0, 100.0), ssc.OrgSeconds("acme", T0 + 10, 1530.0)]
    check = ssc.check_cpu(rows, BOUNDS, [])
    assert check.verdict == ssc.FAIL
    assert "acme: at most 153.0 busy vCPU" in check.lines[1]


def test_only_the_named_orgs_are_judged() -> None:
    rows = [ssc.OrgSeconds("busy", T0, 9000.0), ssc.OrgSeconds("acme", T0, 100.0)]
    assert ssc.check_cpu(rows, BOUNDS, ["acme"]).verdict == ssc.PASS


@pytest.mark.parametrize("rows", [[], [ssc.OrgSeconds("beta", T0, 10.0)]])
def test_a_named_org_with_no_statement_is_not_measured(rows: list[ssc.OrgSeconds]) -> None:
    check = ssc.check_cpu(rows, BOUNDS, ["acme"])
    assert check.verdict == ssc.UNMEASURED
    assert check.lines[-1] == "no statement in the window: acme"


# (b) each org's threads


def test_an_orgs_counted_threads_at_once_within_its_bound_pass() -> None:
    full = [running(request=f"r{n}", statement=f"r{n}:1:n") for n in range(76)]
    watched = ssc.Watched(
        [sample(*full, running(statement="w", counted=False, threads=0)), sample(running())]
    )
    check = ssc.check_threads(watched, BOUNDS, [])
    assert check.verdict == ssc.PASS
    assert (
        check.lines[1]
        == "acme: at most 152 threads in 76 counted statements at once (1 uncounted beside)"
    )


def test_an_org_past_its_threads_at_once_fails() -> None:
    over = [running(request=f"r{n}", statement=f"r{n}:1:n") for n in range(77)]
    assert ssc.check_threads(ssc.Watched([sample(*over)]), BOUNDS, []).verdict == ssc.FAIL


def test_a_statement_on_two_replicas_takes_threads_on_each() -> None:
    # 75 statements, one of them also running as a secondary query on another replica
    rows = [running(request=f"r{n}", statement=f"r{n}:1:n") for n in range(75)]
    rows.append(running(request="r0", statement="r0:1:n", initial=False, threads=4))
    check = ssc.check_threads(ssc.Watched([sample(*rows)]), BOUNDS, [])
    assert check.verdict == ssc.FAIL
    assert "at most 154 threads in 75 counted statements" in check.lines[1]


def test_uncounted_statements_are_not_summed() -> None:
    rows = [running(statement=f"o{n}", counted=False, threads=8) for n in range(40)]
    check = ssc.check_threads(ssc.Watched([sample(running(), *rows)]), BOUNDS, [])
    assert check.verdict == ssc.PASS
    assert (
        "at most 2 threads in 1 counted statement at once (40 uncounted beside)" in check.lines[1]
    )


def test_threads_with_nothing_counted_are_not_measured() -> None:
    watched = ssc.Watched([sample(running(counted=False))])
    assert ssc.check_threads(watched, BOUNDS, []).verdict == ssc.UNMEASURED
    assert ssc.check_threads(ssc.Watched([sample()]), BOUNDS, ["acme"]).verdict == ssc.UNMEASURED


def test_a_watch_that_stopped_early_passes_nothing_but_still_fails() -> None:
    passing = ssc.Watched([sample(running())], "OSError: gone")
    check = ssc.check_threads(passing, BOUNDS, [])
    assert check.verdict == ssc.UNMEASURED
    assert check.lines[-1] == "sampling stopped early: OSError: gone"
    over = [running(request=f"r{n}", statement=f"r{n}:1:n") for n in range(77)]
    assert ssc.check_threads(ssc.Watched([sample(*over)], "x"), BOUNDS, []).verdict == ssc.FAIL


# (c) pool rows held


def test_the_pool_held_whole_passes_and_names_its_holders() -> None:
    watched = ssc.Watched([sample(pool={"noisy": 4}), sample(pool={"noisy": 20, "loud": 10})])
    check = ssc.check_pool(watched, BOUNDS)
    assert check.verdict == ssc.PASS
    assert check.lines == [
        "pool rows held at most 30 of 30; pass line: at most 30, so the orgs past their own "
        "slots run at most 120 threads together",
        "held at the peak by noisy 20, loud 10",
    ]


def test_more_pool_rows_held_than_the_pool_fails() -> None:
    watched = ssc.Watched([sample(pool={"noisy": 31})])
    assert ssc.check_pool(watched, BOUNDS).verdict == ssc.FAIL


def test_a_load_that_never_reached_the_pool_does_not_measure_it() -> None:
    check = ssc.check_pool(ssc.Watched([sample(), sample()]), BOUNDS)
    assert check.verdict == ssc.UNMEASURED
    assert check.lines[-1] == "no pool row held: the load never reached the pool"
    no_pool = BOUNDS._replace(pool=0)
    assert ssc.check_pool(ssc.Watched([sample()]), no_pool).verdict == ssc.PASS


# (d) the pin and the permits


def test_every_counted_statement_pinned_and_two_at_once_pass() -> None:
    watched = ssc.Watched(
        [sample(running(statement="r1:1:n"), running(statement="r1:2:n"), running("beta", "r2"))]
    )
    check = ssc.check_pin(ssc.Ended({2: 900}), watched, BOUNDS)
    assert check.verdict == ssc.PASS
    assert check.lines == [
        "counted statements that ended in the window, each counted once on each replica "
        "that ran it: 900; unpinned or above 2 threads: 0",
        "most counted statements of one request running at once 2 (request r1)",
        "pass line: every counted statement pinned, at max_threads 2 or below, and at most 2 "
        "of one request running at once",
    ]


def test_a_counted_statement_below_the_pin_passes() -> None:
    # A statement's own `SETTINGS max_threads = 1` beats the slot's pin of 2.
    check = ssc.check_pin(ssc.Ended({2: 9, 1: 3}), ssc.Watched([sample(running())]), BOUNDS)
    assert check.verdict == ssc.PASS


@pytest.mark.parametrize(
    ("threads", "said"), [({2: 9, 8: 1}, "; 1 at 8"), ({2: 9, 0: 2}, "; 2 unpinned")]
)
def test_a_counted_statement_above_the_pin_or_unpinned_fails(
    threads: dict[int, int], said: str
) -> None:
    check = ssc.check_pin(ssc.Ended(threads), ssc.Watched([sample(running())]), BOUNDS)
    assert check.verdict == ssc.FAIL
    assert check.lines[0].endswith(said)


def test_a_request_with_three_counted_statements_at_once_fails() -> None:
    three = [running(statement=f"r1:{n}:n") for n in range(3)]
    check = ssc.check_pin(ssc.Ended({2: 3}), ssc.Watched([sample(*three)]), BOUNDS)
    assert check.verdict == ssc.FAIL
    assert check.lines[1] == "most counted statements of one request running at once 3 (request r1)"


def test_a_statement_on_another_replica_or_uncounted_is_not_another_permit() -> None:
    rows = [
        running(statement="r1:1:n"),
        running(statement="r1:2:n"),
        running(statement="r1:1:n", initial=False),
        running(statement="r1:3:n", counted=False),
    ]
    assert ssc.check_pin(ssc.Ended({2: 2}), ssc.Watched([sample(*rows)]), BOUNDS).verdict == (
        ssc.PASS
    )


def test_statements_that_name_no_request_are_not_one_request() -> None:
    # Private work's counted statements carry no request id: each is its own statement, and
    # the check says how many it could not judge.
    rows = [running(request="", statement=f"uuid-{n}") for n in range(3)]
    ended = ssc.Ended({2: 3}, unnamed=3)
    check = ssc.check_pin(ended, ssc.Watched([sample(*rows, running())]), BOUNDS)
    assert check.verdict == ssc.PASS
    assert check.lines[1:3] == [
        "most counted statements of one request running at once 1 (request r1)",
        "3 of them name no request (private work, or work outside a request), so their "
        "permits are not judged",
    ]
    only_unnamed = ssc.check_pin(ended, ssc.Watched([sample(*rows)]), BOUNDS)
    assert only_unnamed.verdict == ssc.UNMEASURED


def test_the_pin_with_no_counted_statement_is_not_measured() -> None:
    check = ssc.check_pin(ssc.Ended({}), ssc.Watched([sample()]), BOUNDS)
    assert check.verdict == ssc.UNMEASURED


def test_sampling_that_stopped_early_is_said_and_passes_nothing() -> None:
    lines = ["figures"]
    check = ssc._verdict("x", lines, failed=False, measured=True, error="OSError: gone")
    assert check.verdict == ssc.UNMEASURED
    assert check.lines == ["figures", "sampling stopped early: OSError: gone"]
    assert lines == ["figures"]


# (e) the CPU a held slot-second


def test_shapes_are_recorded() -> None:
    shapes = [
        ssc.Shape("memory.search", "noisy-default", 120, 60.0, 72.0),
        ssc.Shape("knowledge.search", "", 3, 0.0, 1.0),
    ]
    check = ssc.record_shapes(shapes, {})
    assert check.verdict == ssc.RECORDED
    assert check.lines == [
        "memory.search as noisy-default: 120 requests held 60.0 slot-s and took 72.0 CPU-s, "
        "1.20 CPU a held slot-second"
    ]
    assert ssc.record_shapes([], {}).lines == ["no counted request in the window"]


_NO_REQUEST = (
    "a statement with no request id is private work, such as a search over mirrored sources, "
    "or work outside a request; a shape of its caller would miss its CPU, so no such shape is "
    "recorded"
)


def test_a_shape_of_a_caller_with_private_work_is_not_recorded() -> None:
    # A search over mirrored sources runs as private work, which names no request: its
    # requests keep only the reads before it, so their figure would be far too low.
    shapes = [
        ssc.Shape("knowledge.search", "alice", 1, 0.01, 0.0006),
        ssc.Shape("memory.search", "bob", 4, 2.0, 3.0),
    ]
    check = ssc.record_shapes(shapes, {"alice": ssc.Unnamed(2, 12.0)})
    assert check.verdict == ssc.RECORDED
    assert check.lines == [
        "knowledge.search as alice: not recorded, the caller's 2 counted statements with no "
        "request id took 12.0 CPU-s",
        "memory.search as bob: 4 requests held 2.0 slot-s and took 3.0 CPU-s, 1.50 CPU a "
        "held slot-second",
        _NO_REQUEST,
    ]


def test_a_caller_whose_counted_work_all_names_no_request_is_given() -> None:
    # context.pack, loom_search and memory.stack over mirrored sources count only inside
    # private work, so their requests name no counted statement and have no shape.
    shapes = [ssc.Shape("memory.search", "bob", 4, 2.0, 3.0)]
    unnamed = {"": ssc.Unnamed(1, 0.5), "alice": ssc.Unnamed(40, 240.0)}
    check = ssc.record_shapes(shapes, unnamed)
    assert check.lines[1:] == [
        "alice: 40 counted statements with no request id took 240.0 CPU-s",
        "(the org): 1 counted statement with no request id took 0.5 CPU-s",
        _NO_REQUEST,
    ]
    assert ssc.record_shapes([], {"alice": ssc.Unnamed(40, 240.0)}).lines[0] == (
        "alice: 40 counted statements with no request id took 240.0 CPU-s"
    )


# The statements, on clickhouse-local over recorded rows

_LOG = """CREATE TABLE loom.query_log (
    type String, event_date Date, event_time DateTime, event_time_microseconds DateTime64(6),
    query_start_time DateTime, query_start_time_microseconds DateTime64(6),
    quota_key String, log_comment String, initial_query_id String, is_initial_query UInt8,
    ProfileEvents Map(String, UInt64), Settings Map(String, String)
) ENGINE = Memory"""


def _logged(
    start: float,
    end: float,
    cpu_s: float,
    *,
    key: str = "acme:alice",
    comment: str = "memory.search r1 scan_slot",
    query_id: str = "r1:1:n",
    initial: int = 1,
    threads: str = "2",
) -> str:
    user = int(cpu_s * 1e6)
    return (
        "INSERT INTO loom.query_log SELECT 'QueryFinish', "
        f"toDate(toDateTime({int(end)})), toDateTime({int(end)}), "
        f"fromUnixTimestamp64Micro({int(end * 1e6)}), toDateTime({int(start)}), "
        f"fromUnixTimestamp64Micro({int(start * 1e6)}), '{key}', '{comment}', '{query_id}', "
        f"{initial}, map('UserTimeMicroseconds', {user}, 'SystemTimeMicroseconds', 0), "
        f"map('max_threads', '{threads}')"
    )


def _on_stub(sql: str) -> str:
    return sql.replace("system.query_log", "loom.query_log").replace(
        "system.processes", "loom.processes"
    )


needs_clickhouse = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary"
)


@needs_clickhouse
def test_an_orgs_cpu_is_spread_over_the_10_s_each_statement_ran_in() -> None:
    setup = [
        _LOG,
        _logged(T0, T0 + 20, 20.0),  # 10 CPU-s in each of its two 10 s
        _logged(T0 + 5, T0 + 5, 1.0, key="beta:"),  # an instant statement: all in one
        _logged(T0 - 30, T0 - 25, 50.0),  # before the window
        _logged(T0, T0 + 10, 99.0, key=""),  # of no org
        _logged(T0 + 25, T0 + 35, 8.0),  # half of it after the window's last whole 10 s
    ]
    params = {**ssc.window_params(T0, T0 + 31.5), "bucket": ssc.BUCKET_S}
    rows = clickhouse_local.run(setup, _on_stub(ssc.ORG_CPU_SQL), params)
    got = sorted((r["org"], int(r["at"]) - T0, round(float(r["cpu_s"]), 3)) for r in rows)
    assert got == [("acme", 0, 10.0), ("acme", 10, 10.0), ("acme", 20, 4.0), ("beta", 0, 1.0)]


@needs_clickhouse
def test_the_pins_and_the_shapes_read_only_counted_statements() -> None:
    setup = [
        _LOG,
        _logged(T0, T0 + 1, 1.0),
        _logged(T0 + 0.5, T0 + 1.5, 2.0, query_id="r1:2:n"),
        # the second statement's secondary query on another replica
        _logged(T0 + 0.5, T0 + 1.4, 0.5, query_id="r1:2:n", initial=0),
        _logged(T0 + 10, T0 + 10.2, 0.3, comment="memory.search r2 scan_slot", query_id="r2:1:n"),
        _logged(T0 + 3, T0 + 4, 7.0, comment="memory.search r1", query_id="r1:3:n", threads=""),
        # a statement digest that quotes the mark is not the mark
        _logged(T0 + 3, T0 + 4, 7.0, comment="memory.search r1 x scan_slot y", query_id="r1:4:n"),
        _logged(T0 + 3, T0 + 4, 7.0, key="beta:bob", query_id="r9:1:n", threads="8"),
        # private work: the mark alone and no request id, and its secondary query
        _logged(T0 + 5, T0 + 6, 4.0, comment="scan_slot", query_id="uuid-1", threads="1"),
        _logged(
            T0 + 5, T0 + 6, 1.5, comment="scan_slot", query_id="uuid-1", initial=0, threads="1"
        ),
        _logged(T0 + 5, T0 + 6, 9.0, key="beta:bob", comment="scan_slot", query_id="uuid-2"),
        # uncounted private work, and a counted statement of no org
        _logged(T0 + 5, T0 + 6, 3.0, comment="", query_id="uuid-3"),
        _logged(T0 + 5, T0 + 6, 2.0, key="", comment="scan_slot", query_id="uuid-4"),
    ]
    window = ssc.window_params(T0, T0 + 60)
    pins = clickhouse_local.run(setup, _on_stub(ssc.PINS_SQL), window)
    got = sorted((int(r["threads"]), int(r["statements"]), int(r["unnamed"])) for r in pins)
    # every replica's statements, the unnamed ones and those of no org too
    assert got == [(1, 2, 2), (2, 6, 2), (8, 1, 0)]
    params = {**window, "linger_s": 0.025, "orgs": ["acme"], "shown": ssc.SHOWN}
    shapes = clickhouse_local.run(setup, _on_stub(ssc.SHAPES_SQL), params)
    assert len(shapes) == 1
    shape = shapes[0]
    assert (shape["op"], shape["subject"], int(shape["requests"])) == ("memory.search", "alice", 2)
    # r1 held [0, 1.525] and r2 [10, 10.225]
    assert round(float(shape["held_s"]), 3) == 1.75
    assert round(float(shape["cpu_s"]), 3) == 3.8

    # the counted statements the shapes leave out, by caller of an org: one statement on two
    # replicas
    def unnamed(orgs: list[str]) -> list[tuple[str, int, float]]:
        rows = clickhouse_local.run(setup, _on_stub(ssc.UNNAMED_SQL), {**window, "orgs": orgs})
        return sorted((r["subject"], int(r["statements"]), float(r["cpu_s"])) for r in rows)

    assert unnamed(["acme"]) == [("alice", 1, 5.5)]
    assert unnamed([]) == [("alice", 1, 5.5), ("bob", 1, 9.0)]


@needs_clickhouse
def test_the_running_statements_name_their_org_request_and_mark() -> None:
    setup = [
        "CREATE TABLE loom.processes (quota_key String, initial_query_id String, "
        "is_initial_query UInt8, Settings Map(String, String)) ENGINE = Memory",
        "INSERT INTO loom.processes VALUES "
        "('acme:alice', 'r1:1:n', 1, map('max_threads', '2', 'log_comment', 'memory.search r1 scan_slot')), "
        "('acme:', 'r1:1:n', 0, map('max_threads', '2', 'log_comment', 'memory.search r1 scan_slot')), "
        "('acme:alice', 'r1:2:n', 1, map('log_comment', 'memory.search r1')), "
        "('acme:alice', 'r1:3:n', 1, map('log_comment', 'memory.search r1 x scan_slot y')), "
        "('acme:alice', 'uuid-1', 1, map('max_threads', '2', 'log_comment', 'scan_slot')), "
        "('', 'x', 1, map())",
    ]
    rows = clickhouse_local.run(setup, _on_stub(ssc.RUNNING_SQL), {"mark": scan_slots.MARK})
    got = sorted(
        (
            r["org"],
            r["request"],
            r["statement"],
            int(r["initial"]),
            int(r["threads"]),
            int(r["counted"]),
        )
        for r in rows
    )
    assert got == [
        ("acme", "", "uuid-1", 1, 2, 1),
        ("acme", "r1", "r1:1:n", 0, 2, 1),
        ("acme", "r1", "r1:1:n", 1, 2, 1),
        ("acme", "r1", "r1:2:n", 1, 0, 0),
        ("acme", "r1", "r1:3:n", 1, 0, 0),
    ]


@needs_clickhouse
def test_every_statement_parses_on_every_replica() -> None:
    params = {
        **ssc.window_params(T0, T0 + 60),
        "bucket": 10,
        "linger_s": 0.025,
        "orgs": ["acme"],
        "shown": 10,
    }
    for sql in ssc.STATEMENTS:
        bound = {k: v for k, v in params.items() if "{" + k + ":" in sql}
        for text in (sql, on_every_replica(sql, "default")):
            assert clickhouse_local.run([], f"SELECT explain FROM (EXPLAIN AST {text})", bound)


# The run


class _Result:
    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.column_names = tuple(rows[0]) if rows else ()
        self.result_rows = [tuple(r.values()) for r in rows]


class FakeCH:
    """A raw client over a cell whose figures pass every check; it records each statement
    with its parameters and settings."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
        self.now = float(T0)
        self.running = [
            {
                "org": "acme",
                "request": "r1",
                "statement": "r1:1:n",
                "initial": 1,
                "threads": 2,
                "counted": 1,
            }
        ]
        self.cpu = [{"org": "acme", "at": T0, "cpu_s": 600.0}]
        self.pins = [{"threads": 2, "statements": 40, "unnamed": 0}]
        self.fail: str = ""

    def query(self, sql: str, parameters: Any = None, settings: Any = None) -> _Result:
        self.calls.append((sql, dict(parameters or {}), dict(settings or {})))
        assert sql.lstrip().upper().startswith("SELECT"), sql
        if self.fail and self.fail in sql:
            raise RuntimeError("Code: 241. DB::Exception: Memory limit exceeded")
        if sql == ssc.CLOCK_SQL:
            self.now += 60
            return _Result([{"now_s": self.now}])
        if "system.processes" in sql:
            return _Result(self.running)
        if "GROUP BY org, at" in sql:
            return _Result(self.cpu)
        if "GROUP BY threads" in sql:
            return _Result(self.pins)
        if "GROUP BY op, subject" in sql:
            return _Result(
                [
                    {
                        "op": "memory.search",
                        "subject": "s",
                        "requests": 10,
                        "held_s": 5.0,
                        "cpu_s": 6.0,
                    }
                ]
            )
        if "GROUP BY subject" in sql:
            return _Result([])
        raise AssertionError(f"unexpected statement: {sql}")


class _Postgres:
    """The cell's Postgres, holding `held` pool rows by org; the run's waits."""

    def __init__(self, held: dict[str, int]) -> None:
        self.held = held
        self.sent: list[tuple[str, tuple[Any, ...]]] = []
        self.waits: list[float] = []

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        self.sent.append((sql, args))
        return [{"holder_org": o, "held": n} for o, n in self.held.items()]


@pytest.fixture
def cell(monkeypatch: pytest.MonkeyPatch) -> _Postgres:
    """A Postgres-authority cell at the cell values, its Postgres holding 12 pool rows; the
    run's waits and its settings and authority reads stubbed."""
    monkeypatch.setattr(settings, "storage_authority", "postgres")
    monkeypatch.setattr(settings, "ch_cluster", "default")
    monkeypatch.setattr(settings, "memory_search_org_vector_slots", 8)
    monkeypatch.setattr(settings, "memory_search_cell_pool_slots", 30)
    monkeypatch.setattr(settings, "memory_search_slot_statements", 2)
    monkeypatch.setattr(settings, "memory_search_scan_max_threads", 2)
    monkeypatch.setattr(settings, "memory_search_slot_linger_ms", 25)
    postgres = _Postgres({"noisy": 12})

    async def wait(seconds: float) -> None:
        postgres.waits.append(seconds)

    async def nothing(*_a: Any, **_kw: Any) -> None:
        return None

    @asynccontextmanager
    async def dedicated(**_kw: Any) -> AsyncIterator[_Postgres]:
        yield postgres

    monkeypatch.setattr(ssc, "_sleep", wait)
    monkeypatch.setattr(settings_overrides, "refresh", nothing)
    monkeypatch.setattr(pg_profile, "check_configured", nothing)
    monkeypatch.setattr(pg, "dedicated", dedicated)
    return postgres


def test_a_cell_within_every_bound_passes(
    cell: _Postgres, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeCH()
    assert ssc.main(["--org", "acme", "--minutes", "1"], ch=fake) == 0
    out = capsys.readouterr().out
    assert "(a) each org's ClickHouse CPU: PASS" in out
    assert "(e) the CPU a held slot-second, by shape: RECORDED" in out
    assert out.rstrip().endswith("verdict PASS")
    # 60 samples, one a second, then the wait for the log
    assert cell.waits == [ssc.SAMPLE_S] * 59 + [ssc.LOG_WAIT_S]
    assert len(cell.sent) == 60
    assert cell.sent[0] == (ssc.POOL_HELD_SQL, (scan_slots.POOL,))
    assert all(s["log_comment"] == ssc.TAG for _, _, s in fake.calls)
    system = [sql for sql, _, _ in fake.calls if "system." in sql]
    assert system and all("clusterAllReplicas('default', system." in sql for sql in system)


def test_a_failed_check_fails_the_run(cell: _Postgres) -> None:
    fake = FakeCH()
    fake.pins = [
        {"threads": 2, "statements": 40, "unnamed": 0},
        {"threads": 0, "statements": 1, "unnamed": 0},
    ]
    assert ssc.main(["--minutes", "1"], ch=fake) == 1


def test_a_read_that_fails_leaves_its_check_unmeasured(
    cell: _Postgres, capsys: pytest.CaptureFixture[str]
) -> None:
    fake = FakeCH()
    fake.fail = "GROUP BY threads"
    assert ssc.main(["--minutes", "1"], ch=fake) == 2
    assert "(d) the pin and the permits: NOT MEASURED\n  could not read: RuntimeError" in (
        capsys.readouterr().out
    )


def test_settings_that_bound_no_org_fail_before_any_sample(
    cell: _Postgres, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(settings, "memory_search_scan_max_threads", 0)
    fake = FakeCH()
    assert ssc.main(["--minutes", "1"], ch=fake) == 1
    assert fake.calls == [] and cell.sent == []
    assert "verdict FAIL: LOOM_MEMORY_SEARCH_SLOT_STATEMENTS and" in capsys.readouterr().out


def test_the_clickhouse_authority_is_not_measured(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    fake = FakeCH()
    assert ssc.main([], ch=fake) == 2
    assert fake.calls == []


async def test_the_cells_reads_refuse_a_keyword_they_do_not_know() -> None:
    # The settings and authority readers take the cell as their client.
    cell = ssc.Cell(FakeCH(), cluster="")
    assert await cell.query_one(ssc.CLOCK_SQL) == {"now_s": T0 + 60}
    with pytest.raises(TypeError):
        await cell.query_all(ssc.CLOCK_SQL, settings={"max_threads": 8})  # type: ignore[call-arg]


def test_the_arguments_are_checked() -> None:
    for argv in (["--minutes", "0"], ["--minutes", "61"], ["--org", ""]):
        with pytest.raises(SystemExit):
            ssc.parse(argv)
    assert ssc.parse(["--org", "a", "--org", "b"]).org == ["a", "b"]
