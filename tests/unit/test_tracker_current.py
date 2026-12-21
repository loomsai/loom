"""A snapshot table is read as its current rows: each key once, from its latest row in a
window measured from now, with the retired and tier filters applied to that latest row.
One version rule matches a version and every version that extends it at a dot. The
statement text is checked here, and run on clickhouse-local where the binary is
installed."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from server.tracker.domain.columns import INSTANCES
from server.tracker.domain.current import (
    CURRENT,
    CurrentRule,
    TierFilter,
    counted_text,
    current_keys_sql,
    current_params,
    current_sql,
    normalise_version,
    rule_counted,
    rule_needs,
    rule_text,
    version_match_sql,
)
from tests.unit.clickhouse_local import CLICKHOUSE, run

RISK = "component_risk_snapshot"


def test_the_latest_row_carries_every_column_and_the_filters_read_it_by_position() -> None:
    sql = current_sql(INSTANCES, "db", ["org_name", "instance_id", "state"], tier_applies=True)
    assert sql == (
        "(SELECT _k AS instance_id, _t AS snapshot_at, tupleElement(_r, 1) AS org_name,"
        " tupleElement(_r, 2) AS state"
        " FROM (SELECT instance_id AS _k, max(snapshotted_at) AS _t,"
        " argMax(tuple(org_name, state, is_retired, environment), snapshotted_at) AS _r"
        f" FROM db.{INSTANCES}"
        " WHERE snapshotted_at >= now64(3) - INTERVAL {cur_window:UInt16} DAY"
        " GROUP BY instance_id)"
        " WHERE ifNull(tupleElement(_r, 3), 0) = 0"
        " AND (lower(ifNull(tupleElement(_r, 4), '')) = ''"
        " OR lower(ifNull(tupleElement(_r, 4), '')) IN {cur_keep:Array(String)}))"
    )


def test_without_the_tier_column_every_environment_counts() -> None:
    sql = current_sql(INSTANCES, "db", ["state"], tier_applies=False)
    assert "environment" not in sql and "cur_keep" not in sql
    assert sql.endswith("GROUP BY instance_id) WHERE ifNull(tupleElement(_r, 2), 0) = 0)")
    assert rule_counted(INSTANCES, tier_applies=False)["environments"] == (
        "any (the source has no environment column)"
    )


def test_a_key_filter_narrows_the_keys_before_the_latest_row_is_picked() -> None:
    sql = current_sql(
        RISK, "db", ["total_bugs"], key_filter="component IN {c:Array(String)}", tier_applies=True
    )
    assert (
        "WHERE computed_at >= now64(3) - INTERVAL {cur_window:UInt16} DAY"
        " AND component IN {c:Array(String)} GROUP BY component)" in sql
    )
    # a rule without a retired column or a tier filters nothing on the latest row
    assert sql.endswith("GROUP BY component))")


def test_a_key_filter_keeps_the_keys_with_a_matching_row_in_the_window() -> None:
    assert current_keys_sql(INSTANCES, "db", "org_id = {o:String}") == (
        f"instance_id IN (SELECT instance_id FROM db.{INSTANCES}"
        " WHERE snapshotted_at >= now64(3) - INTERVAL {cur_window:UInt16} DAY"
        " AND org_id = {o:String})"
    )


def test_the_rule_binds_its_window_and_the_environments_it_keeps() -> None:
    assert current_params(INSTANCES) == {"cur_window": 7, "cur_keep": ["production"]}
    assert current_params("release_health_snapshot") == {"cur_window": 365}


def test_a_rule_needs_its_table_snapshot_time_and_retired_column() -> None:
    assert rule_needs(INSTANCES) == (
        INSTANCES,
        f"{INSTANCES}.snapshotted_at",
        f"{INSTANCES}.is_retired",
    )
    assert rule_needs(RISK) == (RISK, f"{RISK}.computed_at")


def test_a_read_says_what_it_counted() -> None:
    c = rule_counted(INSTANCES, tier_applies=True)
    assert c == {
        "latest_per": "instance_id",
        "window_days": 7,
        "retired": "left out",
        "environments": ["production"],
    }
    assert counted_text(c) == (
        "latest per instance_id in 7 days, retired left out, environments production or unset"
    )
    assert counted_text(rule_counted(RISK, tier_applies=True)) == "latest per component in 7 days"
    assert rule_text(RISK) == (
        "Each component counts once, from its row with the latest computed_at in the last 7 days."
    )
    assert "left out when that row's is_retired is 1" in rule_text(INSTANCES)


def test_the_version_rule_is_equal_or_a_prefix_at_a_dot() -> None:
    assert version_match_sql("ver") == (
        "(ver = {v:String} OR startsWith(ver, concat({v:String}, '.')))"
    )
    assert normalise_version("3.4.") == "3.4"
    assert normalise_version(" 3.4 ") == "3.4"
    assert normalise_version(".") == ""


@pytest.mark.parametrize(
    "bad",
    [
        {"window_days": 0},
        {"window_days": 366},
        {"key": "instance id"},
        {"snapshot_time": "1st"},
        {"retired": "is retired"},
    ],
)
def test_a_rule_refuses_an_unbounded_window_or_an_identifier_that_is_not_one(bad) -> None:
    rule = {"key": "instance_id", "snapshot_time": "snapshotted_at", "window_days": 7, **bad}
    with pytest.raises(ValidationError):
        CurrentRule.model_validate(rule)


def test_a_tier_keeps_between_one_and_sixteen_values() -> None:
    with pytest.raises(ValidationError):
        TierFilter(column="environment", keep=())
    with pytest.raises(ValidationError):
        TierFilter(column="environment", keep=tuple(str(i) for i in range(17)))


def test_every_rule_names_a_table_the_contract_knows() -> None:
    from server.tracker.domain.columns import COLUMNS_READ

    for table, rule in CURRENT.items():
        cols = COLUMNS_READ[table]
        named = [rule.key, rule.snapshot_time, rule.retired, rule.tier and rule.tier.column]
        assert all(c in cols for c in named if c), table


# --- on clickhouse-local ---------------------------------------------------------

_TABLE = f"""
CREATE TABLE loom.{INSTANCES} (
    instance_id UInt64, snapshotted_at DateTime64(3), is_retired UInt8,
    environment String, clickhouse_version String, note String
) ENGINE = Memory
"""


def _row(
    key: int, hours_ago: int, version: str, note: str, *, retired: int = 0, env: str = "production"
) -> str:
    return (
        f"({key}, now64(3) - INTERVAL {hours_ago} HOUR, {retired}, '{env}', '{version}', '{note}')"
    )


# Three snapshots per key; `note` marks the row a key's current row must come from.
_ROWS = [
    # the latest row decides the version: counted
    _row(1, 72, "3.3.9.1", "old"),
    _row(1, 48, "3.3.9.1", "old"),
    _row(1, 1, "3.4.1.7", "latest"),
    # retired at its latest snapshot: left out, although it ran before
    _row(2, 72, "3.4.2.1", "old"),
    _row(2, 48, "3.4.2.1", "old"),
    _row(2, 1, "3.4.2.1", "latest", retired=1),
    # moved out of production at its latest snapshot: left out
    _row(3, 72, "3.4.0.5", "old"),
    _row(3, 48, "3.4.0.5", "old"),
    _row(3, 1, "3.4.0.5", "latest", env="staging"),
    # no environment counts as any; retired once, live now: counted
    _row(4, 72, "3.4", "old", retired=1),
    _row(4, 48, "3.4", "old", retired=1),
    _row(4, 2, "3.4", "latest", env=""),
    # every snapshot older than the window: left out
    _row(5, 24 * 10, "3.4.3.3", "old"),
    _row(5, 24 * 9, "3.4.3.3", "old"),
    _row(5, 24 * 8, "3.4.3.3", "latest"),
]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_current_rows_on_clickhouse_local() -> None:
    cur = current_sql(INSTANCES, "loom", ["clickhouse_version", "note"], tier_applies=True)
    rows = run(
        [_TABLE, f"INSERT INTO loom.{INSTANCES} VALUES {', '.join(_ROWS)}"],
        f"SELECT instance_id, clickhouse_version, note,"
        f" dateDiff('minute', snapshot_at, now64(3)) AS age_min FROM {cur} ORDER BY instance_id",
        current_params(INSTANCES),
    )
    assert [(r["instance_id"], r["clickhouse_version"], r["note"]) for r in rows] == [
        (1, "3.4.1.7", "latest"),
        (4, "3.4", "latest"),
    ]
    # `snapshot_at` is the key's latest snapshot time
    assert 55 <= rows[0]["age_min"] <= 65 and 115 <= rows[1]["age_min"] <= 125
    # without the tier column the non-production key counts too
    cur = current_sql(INSTANCES, "loom", ["note"], tier_applies=False)
    rows = run(
        [_TABLE, f"INSERT INTO loom.{INSTANCES} VALUES {', '.join(_ROWS)}"],
        f"SELECT instance_id FROM {cur} ORDER BY instance_id",
        current_params(INSTANCES),
    )
    assert [r["instance_id"] for r in rows] == [1, 3, 4]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_a_key_filter_on_a_matching_row_keeps_the_same_current_rows_on_clickhouse_local() -> None:
    """A predicate applied again on the current rows keeps the same rows with the key
    filter as without it: key 1 ran 3.3 only before its latest row, and stays out."""
    match = version_match_sql("clickhouse_version")
    keys = current_keys_sql(INSTANCES, "loom", match)
    setup = [_TABLE, f"INSERT INTO loom.{INSTANCES} VALUES {', '.join(_ROWS)}"]

    def matching(v: str, key_filter: str) -> list[int]:
        cur = current_sql(
            INSTANCES, "loom", ["clickhouse_version"], key_filter=key_filter, tier_applies=True
        )
        sql = f"SELECT instance_id FROM {cur} WHERE {match} ORDER BY instance_id"
        return [r["instance_id"] for r in run(setup, sql, {**current_params(INSTANCES), "v": v})]

    for v, want in (("3.3", []), ("3.4", [1, 4])):
        assert matching(v, "") == matching(v, keys) == want


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_an_unset_retired_flag_or_environment_counts_on_clickhouse_local() -> None:
    """A view may declare both columns `Nullable`: a NULL reads as live and as any
    environment, as 0 and '' do, and never drops the instance."""
    table = (
        f"CREATE TABLE loom.{INSTANCES} (instance_id UInt64, snapshotted_at DateTime64(3),"
        " is_retired Nullable(UInt8), environment Nullable(String)) ENGINE = Memory"
    )
    values = [
        "(1, now64(3), NULL, NULL)",
        "(2, now64(3), NULL, 'production')",
        "(3, now64(3), 0, NULL)",
        "(4, now64(3), 1, NULL)",
        "(5, now64(3), NULL, 'staging')",
        # the environment compares in any case
        "(6, now64(3), 0, 'Production')",
    ]
    rows = run(
        [table, f"INSERT INTO loom.{INSTANCES} VALUES {', '.join(values)}"],
        f"SELECT instance_id FROM {current_sql(INSTANCES, 'loom', [], tier_applies=True)}"
        " ORDER BY instance_id",
        current_params(INSTANCES),
    )
    assert [r["instance_id"] for r in rows] == [1, 2, 3, 6]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_version_rule_on_clickhouse_local() -> None:
    rows = run(
        [],
        "SELECT ver FROM (SELECT arrayJoin(['3.4', '3.4.1.7', '3.40', '3.41.2']) AS ver)"
        f" WHERE {version_match_sql('ver')} ORDER BY ver",
        {"v": normalise_version("3.4.")},
    )
    assert [r["ver"] for r in rows] == ["3.4", "3.4.1.7"]
