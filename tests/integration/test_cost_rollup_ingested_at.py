"""The cost rollup resumes from `ingested_at` with one mark per month (migration
168), and cost.summary reads it with the live tail of what it has not folded.

Each test builds the pre-168 rollup in a private database: the table and the
old ts-based query of 110, then runs the cutover hook on it. Rows carry an
explicit `ingested_at` in the past, so a refresh folds them without waiting out
the 70 s margin. The view is refreshed by hand and stopped between refreshes."""

from __future__ import annotations

import asyncio
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from server.core.paths import MIGRATIONS_DIR
from server.core.schema import view_cutover
from server.core.schema.journal import split_statements
from server.core.schema.migrate import definer_rewrite
from server.insights.store import cost as cost_store
from server.observability import otel_probes
from tests.integration._resources import ch_client_from_env, unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

VIEW = "agent_cost_rollup_refresh"
CUTOVER = MIGRATIONS_DIR / "168_cost_rollup_ingested_at.sql"
_EVENT_COLUMNS = (
    "ts",
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "operation",
    "request_id",
    "latency_ms",
    "upstream_cost_usd",
    "success",
    "ingested_at",
)
# N-1's live tail, as cost.py wrote it before 168.
_OLD_TAIL = (
    "SELECT count() FROM (SELECT ts, org FROM loom.agent_events UNION ALL "
    "SELECT ts, org FROM loom.agent_events_private) WHERE org = {org:String} "
    "AND ts > (SELECT max(ts_hwm) FROM loom.agent_cost_rollup_daily)"
)


class World:
    """A private database holding agent_events, agent_events_private and the
    rollup, which every statement names as `loom.`."""

    def __init__(self, raw: Any, db: str) -> None:
        self.raw = raw
        self.db = db
        self.org = unique_org("cost-rollup")

    def sql(self, statement: str) -> str:
        return definer_rewrite(statement).replace("loom.", self.db + ".")

    # The sync surface view_cutover.apply drives.
    def command(self, statement: str, settings: dict[str, int] | None = None) -> None:
        self.raw.command(self.sql(statement), settings=settings)

    def query(self, statement: str, parameters: dict[str, Any] | None = None) -> Any:
        return self.raw.query(self.sql(statement), parameters=parameters)

    # The async surface the cost store reads through.
    async def query_all(self, statement: str, params: dict[str, Any] | None = None) -> list:
        result = self.query(statement, params)
        return [dict(zip(result.column_names, row, strict=True)) for row in result.result_rows]

    async def query_one(self, statement: str, params: dict[str, Any] | None = None) -> Any:
        rows = await self.query_all(statement, params)
        return rows[0] if rows else None

    def insert(self, ts: datetime, ingested_at: datetime, *, org: str | None = None) -> None:
        row = [
            ts,
            org or self.org,
            "notes",
            "agent",
            "u",
            "s",
            "memory.ask",
            uuid.uuid4().hex,
            7,
            0.25,
            True,
            ingested_at,
        ]
        self.raw.insert(f"{self.db}.agent_events", [row], column_names=list(_EVENT_COLUMNS))

    def refresh(self) -> None:
        for statement in (
            f"SYSTEM START VIEW loom.{VIEW}",
            f"SYSTEM REFRESH VIEW loom.{VIEW}",
            f"SYSTEM WAIT VIEW loom.{VIEW}",
            f"SYSTEM STOP VIEW loom.{VIEW}",
        ):
            self.command(statement)

    def cutover_statements(self) -> list[str]:
        sql = CUTOVER.read_text()
        return list(view_cutover.targets_in(sql, split_statements(sql)))

    def cutover(self) -> None:
        view_cutover.apply(self, VIEW, self.cutover_statements(), settings_for=lambda _: {})
        self.command(f"SYSTEM STOP VIEW loom.{VIEW}")

    def scalar(self, statement: str, params: dict[str, Any] | None = None) -> Any:
        return self.query(statement, params).result_rows[0][0]

    def ledger_by_day(self, org: str | None = None) -> dict[date, int]:
        rows = self.query(
            "SELECT toDate(ts, 'UTC'), count() FROM loom.agent_events "
            "WHERE org = {org:String} GROUP BY 1",
            {"org": org or self.org},
        ).result_rows
        return dict(rows)

    def rolled_by_day(self, org: str | None = None) -> dict[date, int]:
        rows = self.query(
            "SELECT day, countMerge(ops_state) FROM loom.agent_cost_rollup_daily "
            "WHERE org = {org:String} GROUP BY day",
            {"org": org or self.org},
        ).result_rows
        return {d: n for d, n in rows if n}

    def summary_ops(self) -> int:
        params = {"org": self.org, "from_d": date(2000, 1, 1), "to_d": date(2100, 1, 1)}
        rows = asyncio.run(
            cost_store.summary_rows(
                "",
                params,
                dims=[],
                scan=False,
                include_cache=False,
                include_marked=True,
                unpriced_marked=True,
                groups=None,
                ch=self,  # type: ignore[arg-type]
            )
        )
        return sum(int(r["ops"]) for r in rows)


def _old_query() -> str:
    """The rollup's query as 110 left it."""
    sql = (MIGRATIONS_DIR / "110_private_event_storage.sql").read_text()
    stmt = next(
        s for s in split_statements(sql) if s.startswith(f"ALTER TABLE loom.{VIEW} MODIFY QUERY")
    )
    return stmt.split("MODIFY QUERY", 1)[1]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    raw = ch_client_from_env(settings={"session_timezone": "UTC"})
    db = "cost_rollup_" + uuid.uuid4().hex[:12]
    monkeypatch.setattr(view_cutover, "database", lambda: db)
    raw.command(f"CREATE DATABASE {db} ENGINE = Atomic")
    try:
        for table in ("agent_events", "agent_events_private"):
            raw.command(f"CREATE TABLE {db}.{table} AS loom.{table}")
            raw.command(f"ALTER TABLE {db}.{table} DROP CONSTRAINT IF EXISTS ordinary_events_only")
        # The table as 168's ADD COLUMN leaves it, under the old query.
        raw.command(f"CREATE TABLE {db}.agent_cost_rollup_daily AS loom.agent_cost_rollup_daily")
        world = World(raw, db)
        world.command(
            f"CREATE MATERIALIZED VIEW loom.{VIEW} REFRESH EVERY 1 MINUTE "
            f"APPEND TO loom.agent_cost_rollup_daily AS {_old_query()}"
        )
        world.command(f"SYSTEM STOP VIEW loom.{VIEW}")
        world.command(f"SYSTEM WAIT VIEW loom.{VIEW}")
        yield world
    finally:
        raw.command(f"DROP DATABASE IF EXISTS {db} SYNC")
        raw.close()


def _now() -> datetime:
    return datetime.now(UTC)


def _fresh() -> datetime:
    """An `ingested_at` past every mark already written (a mark trails its
    refresh by 70 s) that a refresh folds a second from now."""
    return _now() - timedelta(seconds=69)


def _foldable(ingested_at: datetime) -> None:
    """Wait until a refresh's 70 s margin has passed `ingested_at`."""
    while _now() - timedelta(seconds=70) <= ingested_at:
        time.sleep(0.2)


def _month_start(day: date) -> datetime:
    return datetime.combine(day.replace(day=1), datetime.min.time(), UTC)


def _marks(world: World) -> dict[date, datetime]:
    rows = world.query(
        "SELECT day, max(ingested_hwm) FROM loom.agent_cost_rollup_daily "
        "WHERE org = '' AND namespace = '' AND agent = '' AND operation = '' GROUP BY day"
    ).result_rows
    return {d: m.replace(tzinfo=UTC) for d, m in rows}


def _summary_params(world: World, this_month: date) -> dict[str, Any]:
    zero = datetime(1970, 1, 1, tzinfo=UTC)
    return {
        "org": world.org,
        "from_d": date(2000, 1, 1),
        "to_d": date(2100, 1, 1),
        "last_month": cost_store._month_before(this_month),
        "this_month": this_month,
        "last_mark": zero,
        "this_mark": zero,
        "since": zero,
    }


def test_the_cutover_counts_every_row_once(world: World) -> None:
    now = _now()
    # History the old query folded, then rows it had not reached at the cutover.
    for i in range(3):
        world.insert(now - timedelta(minutes=10 - i), now - timedelta(minutes=10 - i))
    world.refresh()
    t = world.scalar("SELECT max(ts_hwm) FROM loom.agent_cost_rollup_daily")
    for i in range(2):
        world.insert(now - timedelta(minutes=5 - i), now - timedelta(minutes=5 - i))
    world.cutover()
    since = world.scalar(
        "SELECT groupUniqArray(ts_hwm) FROM loom.agent_cost_rollup_daily WHERE org = ''"
    )
    assert since == [t], "each window month's sentinel carries T"
    assert world.summary_ops() == 5, "the tail counts the rows past T, the rollup the rest"
    world.refresh()
    assert world.rolled_by_day() == world.ledger_by_day()
    assert world.summary_ops() == 5
    assert _marks(world)[now.date().replace(day=1)] > now - timedelta(minutes=2)
    # A retry finds the new query and runs nothing again.
    world.cutover()
    world.refresh()
    assert world.rolled_by_day() == world.ledger_by_day()


def test_a_retry_after_the_sentinels_and_an_old_refresh_reads_the_larger_t(world: World) -> None:
    now = _now()
    world.insert(now - timedelta(minutes=10), now - timedelta(minutes=10))
    world.refresh()
    insert, _modify = world.cutover_statements()
    world.command(insert)  # the attempt that failed before MODIFY QUERY
    world.insert(now - timedelta(minutes=5), now - timedelta(minutes=5))
    world.refresh()  # a restart let the old query run once more
    world.insert(now - timedelta(minutes=3), now - timedelta(minutes=3))
    world.cutover()
    assert world.summary_ops() == 3
    world.refresh()
    assert world.rolled_by_day() == world.ledger_by_day()
    assert world.summary_ops() == 3


def test_a_row_whose_insert_lagged_its_ts_is_counted(world: World) -> None:
    world.cutover()
    first = _fresh()
    world.insert(_now() - timedelta(seconds=150), first)
    _foldable(first)
    world.refresh()
    assert sum(world.rolled_by_day().values()) == 1
    # Older by ts than the row just folded, taken by ClickHouse after the mark:
    # the old `ts` mark had passed it, the `ingested_at` mark has not.
    late = _now() - timedelta(seconds=66)
    world.insert(_now() - timedelta(seconds=300), late)
    assert world.summary_ops() == 2, "the tail counts it until a refresh folds it"
    assert world.scalar(_OLD_TAIL, {"org": world.org}) == 0, "an older build misses it"
    _foldable(late)
    world.refresh()
    assert world.rolled_by_day() == world.ledger_by_day()
    assert world.summary_ops() == 2


def test_an_older_build_tail_over_the_new_rollup_counts_no_row_twice(world: World) -> None:
    now = _now()
    for i in range(4):
        world.insert(now - timedelta(minutes=6 - i), now - timedelta(minutes=6 - i))
    world.cutover()
    world.refresh()
    assert sum(world.rolled_by_day().values()) == 4
    assert world.scalar(_OLD_TAIL, {"org": world.org}) == 0


def test_each_month_gets_one_part_holding_its_sentinel(world: World) -> None:
    now = _now()
    world.insert(_month_start(now.date()) - timedelta(hours=1), now - timedelta(minutes=5))
    world.insert(now - timedelta(minutes=5), now - timedelta(minutes=5))
    world.cutover()
    world.refresh()
    # Two rows squash into one block anyway: what keeps a large refresh in one
    # block per month is that the query's SETTINGS reach the refresh's INSERT.
    world.raw.command("SYSTEM FLUSH LOGS query_log")
    settings = world.raw.query(
        "SELECT Settings FROM system.query_log WHERE type = 'QueryFinish' "
        "AND query_kind = 'Insert' AND startsWith(log_comment, {c:String}) "
        "ORDER BY event_time_microseconds DESC LIMIT 1",
        parameters={"c": f"refresh of {world.db}.{VIEW}"},
    ).result_rows[0][0]
    assert settings["max_insert_threads"] == "1", settings
    assert settings["min_insert_block_size_bytes"] == "0", settings
    assert int(settings["min_insert_block_size_rows"]) >= 2**32, settings
    parts = world.query(
        "SELECT _part, groupUniqArray(toStartOfMonth(day)), countIf(org = ''), "
        "countIf(org != '') FROM loom.agent_cost_rollup_daily GROUP BY _part"
    ).result_rows
    written = [p for p in parts if p[3]]
    assert len(written) == 2, parts
    for _part, months, sentinels, _rows in written:
        assert len(months) == 1 and sentinels == 1, parts
    assert world.rolled_by_day() == world.ledger_by_day()


def test_a_month_whose_part_was_lost_is_refolded_from_its_own_mark(world: World) -> None:
    world.cutover()
    ingested = _fresh()
    this_month = _now().date().replace(day=1)
    world.insert(_month_start(this_month) - timedelta(hours=1), ingested)
    world.insert(_now() - timedelta(minutes=5), ingested)
    _foldable(ingested)
    world.refresh()
    # The previous month's part of that refresh landed, the current month's did
    # not: drop it, and any later sentinel-only part of the month (START VIEW can
    # run a refresh of its own before REFRESH VIEW).
    part = world.scalar(
        "SELECT _part FROM loom.agent_cost_rollup_daily WHERE org = {org:String} "
        "AND day >= {m:Date}",
        {"org": world.org, "m": this_month},
    )
    later = world.query(
        "SELECT name FROM system.parts WHERE database = {db:String} "
        "AND table = 'agent_cost_rollup_daily' AND active AND partition_id = {p:String} "
        "AND min_block_number >= (SELECT min_block_number FROM system.parts "
        "WHERE database = {db:String} AND table = 'agent_cost_rollup_daily' AND name = {n:String})",
        {"db": world.db, "p": this_month.strftime("%Y%m"), "n": part},
    ).result_rows
    for (name,) in later:
        world.command(f"ALTER TABLE loom.agent_cost_rollup_daily DROP PART '{name}'")
    assert world.summary_ops() == 2, "the tail reads the current month from its old mark"
    world.refresh()
    assert world.rolled_by_day() == world.ledger_by_day()
    assert world.summary_ops() == 2


def test_a_refresh_between_the_two_reads_is_counted_once(world: World, monkeypatch) -> None:
    world.cutover()
    first = _fresh()
    world.insert(_now() - timedelta(minutes=6), first)
    _foldable(first)
    world.refresh()
    second = _fresh()
    world.insert(_now() - timedelta(minutes=5), second)
    _foldable(second)
    read = cost_store.rollup_marks
    reads: list[int] = []

    async def marks_then_refresh(ch: Any) -> Any:
        marks = await read(ch)
        if not reads:
            world.refresh()  # lands between the marks read and the scan
        reads.append(1)
        return marks

    monkeypatch.setattr(cost_store, "rollup_marks", marks_then_refresh)
    assert world.summary_ops() == 2
    assert len(reads) == 2, "the scan saw the newer marks, so the statement ran again"
    # Without the check, marks older than the scan count the folded rows twice.
    sql = cost_store._rollup_summary_sql("", dims=[], include_marked=True, unpriced_marked=True)
    stale = asyncio.run(world.query_all(sql, _summary_params(world, _now().date().replace(day=1))))
    assert sum(int(r["ops"]) for r in stale if not r["is_mark"]) == 4


def test_the_summary_reads_the_rollup_once_and_the_marks_by_the_key(world: World) -> None:
    world.insert(_now() - timedelta(minutes=5), _now() - timedelta(minutes=5))
    world.cutover()
    world.refresh()
    sql = cost_store._rollup_summary_sql("", dims=[], include_marked=True, unpriced_marked=True)
    params = _summary_params(world, _now().date().replace(day=1))
    plan = "\n".join(r[0] for r in world.query("EXPLAIN PLAN " + sql, params).result_rows)
    assert plan.count(f"ReadFromMergeTree ({world.db}.agent_cost_rollup_daily)") == 1, plan
    indexes = "\n".join(
        r[0] for r in world.query("EXPLAIN indexes = 1 " + cost_store._MARKS_SQL).result_rows
    )
    primary = indexes.split("PrimaryKey", 1)[1]
    assert "Keys:" in primary and "org" in primary, indexes


def test_the_missed_rows_gauge_counts_a_row_the_mark_passed(world: World) -> None:
    now = _now()
    for i in range(3):
        world.insert(now - timedelta(minutes=10 - i), now - timedelta(minutes=10 - i))
    world.refresh()
    # Committed after the old query's `ts` mark had passed it: no query folds it.
    world.insert(now - timedelta(minutes=11), now - timedelta(minutes=2))
    world.cutover()
    first = _fresh()
    world.insert(_now() - timedelta(minutes=3), first)
    _foldable(first)
    world.refresh()
    assert world.scalar(otel_probes._COST_MISSED_SQL) == 1, "the old query's rows count once"
    this_month = _now().date().replace(day=1)
    mark = _marks(world)[this_month]
    world.insert(_now() - timedelta(minutes=2), mark - timedelta(seconds=1))
    stale = _month_start(cost_store._month_before(this_month)) - timedelta(days=1)
    world.insert(stale, _now() - timedelta(minutes=1))
    assert world.scalar(otel_probes._COST_MISSED_SQL) == 3


def test_a_row_dated_ahead_of_the_clock_hides_no_later_row_from_an_older_build(
    world: World,
) -> None:
    world.cutover()
    ingested = _fresh()
    world.insert(_now() + timedelta(minutes=2), ingested)
    _foldable(ingested)
    world.refresh()
    assert sum(world.rolled_by_day().values()) == 1
    world.insert(_now(), _now())
    # `ts_hwm` is capped at the refresh's clock: N-1's tail counts the later row,
    # and the future-dated one a second time until the clock passes it.
    assert world.scalar(_OLD_TAIL, {"org": world.org}) == 2
