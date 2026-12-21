"""Each org's cost under the Postgres authority: the hourly rollup's allocation of
ClickHouse's own record of its work, the daily byte gauges, the marks that say what was
rolled up, the lanes' `pub.rows` and the org quota key a job's statements carry
(docs/operations/billing.md, "Cost per org")."""

from __future__ import annotations

import time
import uuid
from datetime import UTC, date, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import ch as ch_module
from server.insights.domain import usage_cost as uc
from server.insights.store import usage
from server.insights.workers import usage_cost_rollup as rollup
from server.llm import customer
from server.llm.identity import NAMES_NONE
from server.observability import usage_meter
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

LANE = uc.LANE
WORKER = uc.WORKER


def _row(org: str = "", kind: str = "", table: str = "", **n: int) -> uc.LogRow:
    return uc.LogRow(
        org=org,
        kind=kind,
        table=table,
        cpu_us=n.get("cpu", 0),
        read_bytes=n.get("read", 0),
        reads=n.get("reads", 0),
        inserts=n.get("inserts", 0),
        written_rows=n.get("written", 0),
    )


# -- allocation -------------------------------------------------------------


def test_a_statement_counts_under_its_quota_keys_org() -> None:
    meters = uc.allocate(
        [
            _row("a", cpu=1000, read=3 << 20, reads=2),
            _row("a", WORKER, "loom.code_chunks", cpu=500, inserts=1, written=10),
            _row("b", cpu=200, reads=1),
        ],
        {},
        {},
        {},
    )
    assert meters["a"] == {
        uc.CPU: 1500,
        uc.READ_KIB: 3 * 1024,
        uc.READS: 2,
        uc.INSERTS: 1,
        uc.WORKER_CPU: 500,
    }
    assert meters["b"] == {uc.CPU: 200, uc.READS: 1}
    # the hour's mark, even with nothing unattributed
    assert meters[uc.UNATTRIBUTED] == {uc.CPU: 0}


def test_statements_with_no_org_are_unattributed() -> None:
    meters = uc.allocate([_row("", cpu=70, reads=1), _row("*", cpu=30)], {}, {}, {})
    assert meters == {uc.UNATTRIBUTED: {uc.CPU: 100, uc.READS: 1}}


def test_the_lanes_work_goes_by_each_orgs_published_revisions() -> None:
    lane = _row("", LANE, "loom.memory", cpu=900, read=0, reads=3, inserts=3, written=300)
    meters = uc.allocate([lane], {}, {"a": 2, "b": 1, "-": 50}, {})
    assert meters["a"] == {uc.CPU: 600, uc.READS: 2, uc.INSERTS: 2}
    assert meters["b"] == {uc.CPU: 300, uc.READS: 1, uc.INSERTS: 1}
    assert meters[uc.UNATTRIBUTED] == {uc.CPU: 0}


def test_the_lanes_work_with_no_revision_published_is_unattributed() -> None:
    meters = uc.allocate([_row("", LANE, cpu=400, inserts=2)], {}, {}, {})
    assert meters == {uc.UNATTRIBUTED: {uc.CPU: 400, uc.INSERTS: 2}}


def test_each_tables_merges_go_by_the_rows_each_org_wrote_into_it() -> None:
    rows = [
        _row("a", table="loom.code_chunks", inserts=1, written=30),
        _row("b", table="loom.code_chunks", inserts=1, written=10),
        _row("", LANE, "loom.memory", inserts=1, written=100),
    ]
    merges = {"loom.code_chunks": 400.0, "loom.memory": 1000.0, "loom.idle": 50.0}
    meters = uc.allocate(rows, merges, {"b": 1}, {})
    assert meters["a"][uc.CPU] == 300
    # its code_chunks share plus every lane-written memory row's merge
    assert meters["b"][uc.CPU] == 100 + 1000
    # a table no org wrote to in the hour
    assert meters[uc.UNATTRIBUTED][uc.CPU] == 50


def test_a_views_target_merges_go_by_the_writers_of_the_table_it_reads() -> None:
    rows = [
        _row("a", table="loom.memory", inserts=1, written=30),
        _row("", LANE, "loom.memory", inserts=1, written=10),
        _row("c", table="loom.session_term_freq", inserts=1, written=40),
    ]
    merges = {"loom.memory_versions": 400.0, "loom.session_term_freq": 800.0}
    sources = {
        "loom.memory_versions": ["loom.memory"],
        "loom.session_term_freq": ["loom.memory", "loom.conversations"],
    }
    meters = uc.allocate(rows, merges, {"b": 1}, sources)
    # a wrote 30 rows into loom.memory and the lanes 10 for b: 300 and 100 of each view
    # target's merges, beside c's 40 rows written into session_term_freq itself
    assert meters["a"][uc.CPU] == 300 + 300
    assert meters["b"][uc.CPU] == 100 + 100
    assert meters["c"][uc.CPU] == 400
    assert meters[uc.UNATTRIBUTED] == {uc.CPU: 0}


def test_a_chain_of_views_goes_back_to_the_first_table_written() -> None:
    sources = {"loom.c": ["loom.b"], "loom.b": ["loom.a"], "loom.a": ["loom.c"]}
    meters = uc.allocate([_row("a", table="loom.a", written=1)], {"loom.c": 90.0}, {}, sources)
    assert meters["a"][uc.CPU] == 90


def test_every_cpu_microsecond_lands_on_one_org() -> None:
    rows = [
        _row("a", cpu=111, table="loom.t", written=1),
        _row("", cpu=222),
        _row("", LANE, "loom.t", cpu=333, written=2),
    ]
    meters = uc.allocate(rows, {"loom.t": 444.0}, {"a": 1, "b": 2}, {})
    assert sum(m.get(uc.CPU, 0) for m in meters.values()) == 111 + 222 + 333 + 444


# -- hours, months and keys -------------------------------------------------


def test_an_hour_is_due_seventy_minutes_after_it_starts() -> None:
    since = datetime(2026, 3, 1, 9, 30, tzinfo=UTC)
    now = datetime(2026, 3, 1, 12, 9, tzinfo=UTC)
    assert uc.due_hours(since, now) == [
        datetime(2026, 3, 1, 9, tzinfo=UTC),
        datetime(2026, 3, 1, 10, tzinfo=UTC),
    ]
    assert uc.due_hours(since, now + timedelta(minutes=1))[-1].hour == 11


def test_a_month_names_its_first_day_and_the_next_months() -> None:
    assert uc.month_bounds("2026-12") == (date(2026, 12, 1), date(2027, 1, 1))
    assert uc.month_bounds("2026-02") == (date(2026, 2, 1), date(2026, 3, 1))
    for bad in ("2026-13", "2026-1", "26-01", "2026/01", "", "abcd-ef"):
        with pytest.raises(ValueError):
            uc.month_bounds(bad)


def test_missing_hours_are_the_due_hours_with_no_rollup() -> None:
    first, after = date(2026, 3, 1), date(2026, 4, 1)
    now = datetime(2026, 3, 1, 4, 5, tzinfo=UTC)
    rolled = {uc.hour_key(datetime(2026, 3, 1, h, tzinfo=UTC)) for h in (0, 2)}
    assert uc.missing_hours(first, after, now, rolled) == ["2026-03-01T01:00:00Z"]
    # 03:00 is due at 04:10
    assert uc.missing_hours(first, after, now + timedelta(minutes=5), rolled) == [
        "2026-03-01T01:00:00Z",
        "2026-03-01T03:00:00Z",
    ]
    # a past month ends at its last hour
    later = datetime(2026, 5, 1, tzinfo=UTC)
    assert len(uc.missing_hours(first, after, later, set())) == 31 * 24
    assert uc.missing_hours(date(2026, 6, 1), date(2026, 7, 1), later, set()) == []


def test_a_rerun_of_an_hour_writes_under_the_same_key() -> None:
    hour = datetime(2026, 3, 1, 5, tzinfo=UTC)
    assert uc.hour_key(hour) == uc.hour_key(hour.replace(minute=0))
    assert uc.hour_key(hour) != uc.hour_key(hour + timedelta(hours=1))
    assert uc.held_key(date(2026, 3, 1)) != uc.held_key(date(2026, 3, 2))


# -- shares -----------------------------------------------------------------

LAW = uc.Law(read_statement_us=1000.0, read_mib_us=100.0, insert_us=2000.0)


def test_compute_weighs_the_cpu_and_the_law_for_what_no_log_records() -> None:
    meters = {uc.CPU: 5000, uc.READS: 2, uc.READ_KIB: 10 * 1024, uc.INSERTS: 1}
    assert uc.compute_weight(meters, LAW) == 5000 + 2000 + 1000 + 2000
    # a read under a MiB still weighs
    assert uc.compute_weight({uc.READ_KIB: 512}, LAW) == 50


def test_the_shares_of_every_line_add_up_and_split_the_unattributed_part() -> None:
    a = {uc.CPU: 3000, uc.HELD_CH: 30, uc.HELD_PG: 10, "requests.read": 3, uc.WORKER_CPU: 1}
    b = {uc.CPU: 1000, uc.HELD_CH: 10, uc.HELD_PG: 30, "requests.write": 1, uc.HELD_BUCKET: 5}
    none = {uc.CPU: 4000, uc.HELD_CH: 60}
    whole = {m: a.get(m, 0) + b.get(m, 0) + none.get(m, 0) for m in {*a, *b, *none}}
    sa, sb = uc.shares(a, whole, none, LAW), uc.shares(b, whole, none, LAW)
    assert sa["clickhouse_compute"] == pytest.approx(0.75)
    assert sa["clickhouse_storage"] == pytest.approx(0.75)
    assert sa["postgres"] == pytest.approx(0.25)
    assert sa["loom_web"] == sa["network"] == pytest.approx(0.75)
    assert sa["loom_workers"] == pytest.approx(1.0) and sb["loom_workers"] == 0.0
    assert sa["bucket"] == 0.0 and sb["bucket"] == pytest.approx(1.0)
    for line in uc.LINES:
        assert sa[line] + sb[line] == pytest.approx(1.0)
    assert uc.unattributed_fraction(whole, none, LAW) == pytest.approx(0.5)
    assert uc.fallback_lines(whole, none, LAW) == []


def test_a_line_no_org_has_a_weight_in_goes_by_compute() -> None:
    # no worker statement ran for an org and no gauge was written: all worker CPU is '-'
    a, b = {uc.CPU: 3000}, {uc.CPU: 1000}
    none = {uc.CPU: 500, uc.WORKER_CPU: 500}
    whole = {uc.CPU: 4500, uc.WORKER_CPU: 500}
    sa, sb = uc.shares(a, whole, none, LAW), uc.shares(b, whole, none, LAW)
    for line in ("loom_workers", "clickhouse_storage", "postgres", "bucket"):
        assert sa[line] == pytest.approx(0.75) and sb[line] == pytest.approx(0.25)
    assert uc.fallback_lines(whole, none, LAW) == [
        "clickhouse_storage",
        "postgres",
        "loom_workers",
        "loom_web",
        "bucket",
        "network",
    ]


def test_with_no_org_weighing_anything_no_line_is_shared() -> None:
    assert uc.shares({}, {uc.CPU: 10}, {uc.CPU: 10}, LAW)["clickhouse_compute"] == 0.0
    assert uc.fallback_lines({uc.CPU: 10}, {uc.CPU: 10}, LAW) == list(uc.LINES)
    assert uc.unattributed_fraction({}, {}, LAW) == 0.0


def test_a_retired_orgs_meters_go_under_no_org() -> None:
    meters = {"a": {uc.CPU: 5, uc.HELD_CH: 2}, "b": {uc.CPU: 1}, uc.UNATTRIBUTED: {uc.CPU: 3}}
    uc.unattribute(meters, ["a", uc.UNATTRIBUTED])
    assert meters == {"b": {uc.CPU: 1}, uc.UNATTRIBUTED: {uc.CPU: 8, uc.HELD_CH: 2}}


def test_not_an_org_is_the_model_calls_set() -> None:
    assert uc.NO_ORG == NAMES_NONE


# -- the month read on real SQL ---------------------------------------------


def _meter(org: str, day: str, meter: str, process: str, version: int, value: int) -> str:
    return (
        "INSERT INTO loom.usage_meter (org, day, meter, process, version, value) VALUES "
        f"('{org}', '{day}', '{meter}', '{process}', {version}, {value})"
    )


P1, P2 = str(uuid.uuid4()), str(uuid.uuid4())
H0 = str(uc.hour_key(datetime(2026, 3, 1, 0, tzinfo=UTC)))
H1 = str(uc.hour_key(datetime(2026, 3, 1, 1, tzinfo=UTC)))


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_month_read_sums_each_processs_latest_total_and_the_cells_whole() -> None:
    setup = [
        ddl("usage_meter"),
        _meter("a", "2026-03-01", "requests.read", P1, 1, 3),
        _meter("a", "2026-03-01", "requests.read", P1, 2, 5),
        _meter("a", "2026-03-02", "requests.read", P2, 1, 4),
        _meter("b", "2026-03-01", uc.CPU, H0, 1, 30),
        _meter("-", "2026-03-01", uc.CPU, H0, 1, 7),
        _meter("-", "2026-03-01", uc.CPU, H1, 1, 0),
        # outside the month
        _meter("a", "2026-04-01", "requests.read", P1, 1, 100),
    ]
    params = {
        "first": date(2026, 3, 1),
        "after": date(2026, 4, 1),
        "orgs": [],
        "none": uc.UNATTRIBUTED,
        "mark": uc.CPU,
    }
    rows = run(setup, usage._MONTH_SQL, params)
    got = {(r["org"], r["meter"]): int(r["value"]) for r in rows}
    assert got == {
        ("a", "requests.read"): 9,
        ("b", uc.CPU): 30,
        ("-", uc.CPU): 7,
        ("", "requests.read"): 9,
        ("", uc.CPU): 37,
    }
    marks = next(r for r in rows if (r["org"], r["meter"]) == ("-", uc.CPU))
    assert sorted(marks["rolled"]) == sorted([H0, H1])
    # named orgs: the whole and the unattributed part still come back
    named = run(setup, usage._MONTH_SQL, {**params, "orgs": ["b"]})
    assert {(r["org"], r["meter"]) for r in named} == {
        ("b", uc.CPU),
        ("-", uc.CPU),
        ("", "requests.read"),
        ("", uc.CPU),
    }


_LOG = """
CREATE TABLE loom.log (
    event_date Date, event_time DateTime, type String, query_kind String, quota_key String,
    log_comment String, query String, tables Array(String), read_bytes UInt64,
    written_rows UInt64, ProfileEvents Map(String, UInt64)
) ENGINE = Memory
"""


def _log(kind: str, query: str, tables: list[str], read: int, written: int, *, aio: int = 0) -> str:
    events = f"map('UserTimeMicroseconds', 10, 'AsyncInsertQuery', {aio})"
    return (
        "INSERT INTO loom.log VALUES ('2026-03-01', '2026-03-01 00:30:00', 'QueryFinish', "
        f"'{kind}', 'a:', '', '{query}', {tables}, {read}, {written}, {events})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_an_insert_counts_under_the_table_it_names_once() -> None:
    views = ["loom.memory_versions", "loom.session_term_freq", "loom.memory", "system.columns"]
    setup = [
        _LOG,
        # a synchronous insert, fenced as a carried write is: its views' targets and the
        # fence's read are in `tables`, and its rows count its views' rows
        _log(
            "Insert",
            "INSERT INTO loom.memory (a) SELECT a FROM input(\\'a String\\')",
            views,
            70,
            5,
        ),
        # an awaited async insert: its own row and its flush row both carry the rows
        _log("Insert", "INSERT INTO loom.memory VALUES", ["loom.memory"], 15, 2, aio=1),
        _log("AsyncInsertFlush", "INSERT INTO `loom`.`memory` (a) FORMAT Values", views, 70, 5),
        _log("Select", "SELECT 1 FROM loom.memory", ["loom.memory"], 1 << 20, 0),
        # an insert-select names its target before the table it reads
        _log(
            "Insert",
            "INSERT INTO loom.chunks SELECT * FROM loom.memory",
            ["loom.chunks", "loom.memory"],
            30,
            3,
        ),
    ]
    sql = usage._LOG_SQL.replace("{source}", "loom.log")
    lo = int(datetime(2026, 3, 1, tzinfo=UTC).timestamp())
    params = {"lo": lo, "hi": lo + 3600, "lane": "pg_lanes", "insert_into": usage._INSERT_INTO}
    got = {r["target"]: r for r in run(setup, sql, params)}
    assert {t: int(r["written"]) for t, r in got.items()} == {
        "loom.memory": 5 + 5,
        "": 0,
        "loom.chunks": 3,
    }
    # read bytes are the read statement's alone
    assert sum(int(r["read_bytes"]) for r in got.values()) == 1 << 20
    assert sum(int(r["inserts"]) for r in got.values()) == 3


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_each_views_target_maps_to_the_table_it_reads() -> None:
    setup = [
        "CREATE TABLE loom.src (org String) ENGINE = MergeTree ORDER BY org",
        "CREATE TABLE loom.`dst-a` (org String) ENGINE = MergeTree ORDER BY org",
        "CREATE TABLE loom.dst_b (org String, n UInt64) ENGINE = SummingMergeTree ORDER BY org",
        "CREATE MATERIALIZED VIEW loom.mv_a TO loom.`dst-a` AS SELECT org FROM loom.src",
        "CREATE MATERIALIZED VIEW loom.mv_b TO loom.dst_b AS SELECT org, count() AS n "
        "FROM loom.src GROUP BY org",
        # refreshed on a timer, not by an insert
        "CREATE MATERIALIZED VIEW loom.mv_c REFRESH EVERY 1 HOUR TO loom.dst_b AS "
        "SELECT org, 1 AS n FROM loom.src",
    ]

    class _Local:
        async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
            return run(setup, sql, params)

    sources = await usage.view_sources(_Local())  # type: ignore[arg-type]
    assert sources == {"loom.dst-a": ["loom.src"], "loom.dst_b": ["loom.src"]}


# -- the worker -------------------------------------------------------------


class _Store:
    """The rollup's store, in memory: what each read answers and every write."""

    def __init__(self, marked: set[tuple[str, uuid.UUID]] | None = None) -> None:
        self.marked = marked or set()
        self.writes: list[tuple[date, uuid.UUID, dict[str, dict[str, int]]]] = []
        self.reads: list[datetime] = []
        self.published: list[str] = []
        self.pg_fails = False
        self.failing: set[datetime] = set()

    async def marks(self, ch: Any, since: date) -> set[tuple[str, uuid.UUID]]:
        return set(self.marked)

    async def view_sources(self, ch: Any) -> dict[str, list[str]]:
        return {"loom.memory_versions": ["loom.memory"]}

    async def read_log(self, ch: Any, lo: datetime, hi: datetime, *, lane: str) -> list[uc.LogRow]:
        assert hi - lo == timedelta(hours=1) and lane == "pg_lanes"
        self.reads.append(lo)
        if lo in self.failing:
            raise TimeoutError("read timed out")
        return [_row("a", cpu=10), _row("", LANE, "loom.memory", cpu=20, written=2)]

    async def read_merges(self, ch: Any, lo: datetime, hi: datetime) -> dict[str, float]:
        return {"loom.memory": 40.0, "loom.memory_versions": 8.0}

    async def day_meter(self, ch: Any, day: date, meter: str) -> dict[str, int]:
        self.published.append(meter)
        return {"b": 1}

    async def write(
        self, ch: Any, day: date, process: uuid.UUID, meters: dict[str, dict[str, int]]
    ) -> None:
        self.writes.append((day, process, meters))

    async def held_pg_bytes(self, timeout_s: float) -> dict[str, int]:
        if self.pg_fails:
            raise TimeoutError("statement timeout")
        return {"a": 100, "b": 0}

    async def held_ch_bytes(self, ch: Any) -> dict[str, int]:
        return {"a": 50, "b": 20}

    async def held_bucket_bytes(self, ch: Any) -> dict[str, int]:
        return {"b": 7}


NOW = datetime(2026, 3, 9, 3, 15, tzinfo=UTC)


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    from server.core import org_registry

    fake = _Store()
    for name in (
        "marks",
        "view_sources",
        "read_log",
        "read_merges",
        "day_meter",
        "write",
        "held_pg_bytes",
        "held_ch_bytes",
        "held_bucket_bytes",
    ):
        monkeypatch.setattr(usage, name, getattr(fake, name))
    monkeypatch.setattr(rollup, "get_client", lambda: object())
    monkeypatch.setattr(rollup, "_now", lambda: NOW)
    monkeypatch.setattr(rollup, "_held_tried", None)
    monkeypatch.setattr(rollup, "_retry_at", {})
    monkeypatch.setattr(org_registry, "retired", lambda org: False)
    return fake


def _gauges_marked(store: _Store) -> None:
    store.marked = {(uc.HELD_CH, uc.held_key(NOW.date()))}


async def test_the_first_pass_of_a_day_writes_each_byte_gauge_once(store: _Store) -> None:
    assert await rollup.run_pass() == 0
    key = uc.held_key(NOW.date())
    assert [(day, process) for day, process, _ in store.writes] == [(NOW.date(), key)] * 3
    # ClickHouse's first, with the day's mark; Postgres's scan last
    assert [m for _, _, m in store.writes] == [
        {"a": {uc.HELD_CH: 50}, "b": {uc.HELD_CH: 20}, uc.UNATTRIBUTED: {uc.HELD_CH: 0}},
        {"b": {uc.HELD_BUCKET: 7}},
        {"a": {uc.HELD_PG: 100}},
    ]
    assert not store.reads
    # the next pass rolls up hours, whatever the gauges' mark says
    await rollup.run_pass()
    assert store.reads


async def test_a_failed_postgres_scan_keeps_the_other_gauges_and_is_not_retried(
    store: _Store,
) -> None:
    store.pg_fails = True
    assert await rollup.run_pass() == 0
    assert [list(m.values())[0] for _, _, m in store.writes] == [
        {uc.HELD_CH: 50},
        {uc.HELD_BUCKET: 7},
    ]
    store.writes.clear()
    await rollup.run_pass()
    assert store.reads and all(p != uc.held_key(NOW.date()) for _, p, _ in store.writes)


async def test_a_pass_rolls_up_the_oldest_due_hours_not_marked(store: _Store) -> None:
    _gauges_marked(store)
    due = uc.due_hours(NOW - rollup.LOOKBACK, NOW)
    store.marked |= {(uc.CPU, uc.hour_key(h)) for h in due[:-30]}
    assert await rollup.run_pass() == rollup.HOURS_PER_PASS
    assert store.reads == due[-30:][: rollup.HOURS_PER_PASS]
    day, process, meters = store.writes[0]
    hour = due[-30]
    assert (day, process) == (hour.date(), uc.hour_key(hour))
    # each hour's lanes go by the revisions published in that hour
    assert store.published[0] == usage_meter.published_meter(hour.hour)
    # the lanes' 20 µs, the memory table's 40 µs of merges and its view target's 8 go to
    # `b`, which published
    assert meters == {"a": {uc.CPU: 10}, "b": {uc.CPU: 68}, uc.UNATTRIBUTED: {uc.CPU: 0}}


async def test_an_hour_that_fails_holds_back_no_later_hour(store: _Store) -> None:
    _gauges_marked(store)
    due = uc.due_hours(NOW - rollup.LOOKBACK, NOW)
    store.marked |= {(uc.CPU, uc.hour_key(h)) for h in due[:-3]}
    store.failing = {due[-3]}
    assert await rollup.run_pass() == 2
    assert store.reads == due[-3:]
    assert [p for _, p, _ in store.writes] == [uc.hour_key(h) for h in due[-2:]]


async def test_a_day_of_failing_hours_leaves_the_next_passes_to_the_later_ones(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    _gauges_marked(store)
    due = uc.due_hours(NOW - rollup.LOOKBACK, NOW)
    store.marked |= {(uc.CPU, uc.hour_key(h)) for h in due[:-30]}
    failing, later = due[-30:-6], due[-6:]
    store.failing = set(failing)
    assert await rollup.run_pass() == 0
    assert store.reads == failing
    store.reads.clear()
    # the failed hours wait, and the next pass rolls up the six after them
    assert await rollup.run_pass() == 6
    assert store.reads == later
    store.marked |= {(uc.CPU, uc.hour_key(h)) for h in later}
    store.reads.clear()
    # then they are tried again
    monkeypatch.setattr(rollup, "_now", lambda: NOW + rollup.RETRY_AFTER)
    store.failing = set()
    await rollup.run_pass()
    assert store.reads[: len(failing)] == failing


async def test_a_retired_orgs_hour_and_gauges_go_under_no_org(
    store: _Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.core import org_registry

    # a required registry holds no row for '-' either
    monkeypatch.setattr(org_registry, "retired", lambda org: org in ("a", uc.UNATTRIBUTED))
    await rollup.run_pass()
    assert all("a" not in m for _, _, m in store.writes)
    assert store.writes[0][2][uc.UNATTRIBUTED] == {uc.HELD_CH: 50}
    _gauges_marked(store)
    store.writes.clear()
    await rollup.run_pass()
    assert store.writes[0][2] == {"b": {uc.CPU: 68}, uc.UNATTRIBUTED: {uc.CPU: 10}}


async def test_a_pass_with_every_hour_marked_reads_nothing(store: _Store) -> None:
    _gauges_marked(store)
    store.marked |= {(uc.CPU, uc.hour_key(h)) for h in uc.due_hours(NOW - rollup.LOOKBACK, NOW)}
    assert await rollup.run_pass() == 0
    assert not store.reads and not store.writes


def test_the_rollup_runs_under_the_postgres_authority_alone() -> None:
    from server.workers import registry

    row = next(r for r in registry._WORKERS if r.name == "usage_cost_rollup")
    assert row.runs_under == "postgres"
    assert row.max_pass_attr == "MAX_PASS_S" and rollup.HELD_SCAN_S < rollup.MAX_PASS_S


# -- the lanes' published revisions -----------------------------------------


async def test_a_lanes_publish_meters_each_orgs_revisions_by_the_hour(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.memory.app import pg_delivery

    async def _publish(claims: list[Any], *, stub: bool = False, confirm: bool = False) -> int:
        return len(claims)

    added: list[tuple[str, int]] = []
    monkeypatch.setattr(pg_delivery, "_publish", _publish)
    monkeypatch.setattr(usage_meter, "count_published", lambda org, n: added.append((org, n)))
    later = time.monotonic() + 60
    claims = [
        SimpleNamespace(org=o, namespace="n", seq=i, deadline=later) for i, o in enumerate("aab")
    ]
    await pg_delivery._publish_marked(claims, pg_delivery._Pass(worker=True))
    assert sorted(added) == [("a", 2), ("b", 1)]
    # an admission's or a reconcile's help runs under the request's own quota key
    added.clear()
    await pg_delivery._publish_marked(claims, pg_delivery._Pass(worker=False))
    assert added == []


def test_published_revisions_count_under_the_hours_meter(monkeypatch: pytest.MonkeyPatch) -> None:
    late = datetime(2026, 3, 9, 23, 59, 30, tzinfo=UTC)
    added: list[tuple[str, str, int, date | None]] = []
    monkeypatch.setattr(usage_meter, "datetime", SimpleNamespace(now=lambda tz: late))
    monkeypatch.setattr(
        usage_meter, "add", lambda org, meter, n, day=None: added.append((org, meter, n, day))
    )
    usage_meter.count_published("a", 3)
    assert added == [("a", "pub.rows.23", 3, date(2026, 3, 9))]
    assert usage_meter.published_meter(7) == "pub.rows.07"


# -- a job's statements carry its org's quota key ---------------------------


@pytest.fixture
def postgres(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: True)


@pytest.mark.usefixtures("postgres")
def test_a_jobs_work_for_an_org_carries_the_orgs_quota_key() -> None:
    assert ch_module.query_settings().get("quota_key") is None
    with customer.for_org("acme"):
        assert ch_module.query_settings()["quota_key"] == "acme:"
    assert ch_module.quota_key_var.get() == ""


@pytest.mark.usefixtures("postgres")
def test_a_requests_own_quota_key_is_kept() -> None:
    ch_module.set_quota_key("acme:alice")
    with customer.for_org("globex"):
        assert ch_module.query_settings()["quota_key"] == "acme:alice"
    assert ch_module.quota_key_var.get() == "acme:alice"


@pytest.mark.usefixtures("postgres")
def test_a_call_for_no_org_sets_no_quota_key() -> None:
    for org in NAMES_NONE:
        with customer.for_org(org):
            assert ch_module.query_settings().get("quota_key") is None


def test_clickhouse_only_sets_no_quota_key_for_a_job(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.core import pg

    monkeypatch.setattr(pg, "enabled", lambda: False)
    with customer.for_org("acme"):
        assert ch_module.query_settings().get("quota_key") is None
