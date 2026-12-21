"""The storage housekeeping readings are gauges, one series per table or view.

CH-free: the transforms are pure and every client is a stub."""

from __future__ import annotations

import datetime as dt
import time
from typing import Any

import pytest

from server.observability import metrics_gauges, otel_probes
from tests.unit.test_code_state_gauges import _Meter

# ------------------------------------------------------------- storage gauges

NOW = dt.datetime(2026, 9, 15, 6, 45, 0, tzinfo=dt.UTC)


def test_storage_series_per_table_and_view() -> None:
    parts = [
        # table, parts, wide, patch, rows, marks, bytes
        ("memory_embeddings", 23, 5, 0, 936_852, 3_697, 12_563_000_000),
        ("memory_embeddings_q", 26, 3, 5, 669_531, 2_630, 8_053_000_000),
        ("memory_term_freq", 13, 0, 0, 5_656_237, 1_571, 143_000_000),
        ("session_summaries", 11, 0, 0, 99_752, 788, 705_000_000),
        ("empty_table", 0, 0, 0, 0, 0, 0),
    ]
    refreshes = [
        ("agent_cost_rollup_refresh", "Scheduled", NOW - dt.timedelta(seconds=45), ""),
        ("memory_exposure_breadth_hourly_refresh", "Scheduled", None, ""),
        ("broken_refresh", "Scheduled", NOW - dt.timedelta(hours=2), "Code: 60. Table missing"),
        ("waiting_refresh", "WaitingForDependencies", NOW.replace(tzinfo=None), ""),
    ]
    s = otel_probes._storage_series_from_rows(parts, refreshes, now=NOW)
    rpm = {a["loom.table"]: v for v, a in s["storage_rows_per_mark"]}
    assert rpm["memory_embeddings"] == pytest.approx(253.4, abs=0.1)
    assert rpm["memory_term_freq"] == pytest.approx(3600.4, abs=0.1)
    assert rpm["empty_table"] == 0.0  # no marks: 0, not a division error
    patch = {a["loom.table"]: v for v, a in s["storage_patch_parts"]}
    assert patch == {
        "memory_embeddings": 0.0,
        "memory_embeddings_q": 5.0,
        "memory_term_freq": 0.0,
        "session_summaries": 0.0,
        "empty_table": 0.0,
    }
    wide = {a["loom.table"]: v for v, a in s["storage_wide_parts"]}
    assert wide["session_summaries"] == 0.0 and wide["memory_embeddings"] == 5.0
    assert {a["loom.table"]: v for v, a in s["storage_bytes_on_disk"]}["memory_embeddings_q"] == (
        8_053_000_000.0
    )
    sched = {a["loom.view"]: v for v, a in s["storage_view_refresh_scheduled"]}
    assert sched == {
        "agent_cost_rollup_refresh": 1.0,
        "memory_exposure_breadth_hourly_refresh": 1.0,
        "broken_refresh": 0.0,
        "waiting_refresh": 0.0,
    }
    age = {a["loom.view"]: v for v, a in s["storage_view_refresh_age_s"]}
    assert age["agent_cost_rollup_refresh"] == 45.0
    assert age["broken_refresh"] == 7200.0
    assert age["waiting_refresh"] == 0.0  # a naive timestamp is read as UTC
    assert "memory_exposure_breadth_hourly_refresh" not in age  # never succeeded: no point


def test_storage_statements_read_metadata_only_over_a_closed_table_list() -> None:
    assert "FROM system.parts" in otel_probes._STORAGE_PARTS_SQL
    assert (
        "{tables:Array(String)}" in otel_probes._STORAGE_PARTS_SQL
        and "GROUP BY table" in otel_probes._STORAGE_PARTS_SQL
    )
    assert "loom.memory" not in otel_probes._STORAGE_PARTS_SQL  # no data table is scanned
    assert "FROM system.view_refreshes" in otel_probes._VIEW_REFRESH_SQL
    assert set(otel_probes.STORAGE_TABLES) >= {
        "memory_embeddings",
        "memory_evidence",
        "code_term_freq",
        "memory_term_freq",
        "session_summaries",
    }
    # the aliases never shadow a source column (the 26.8 analyzer rejects
    # `sum(rows) AS rows` inside another aggregate)
    for sql in (otel_probes._STORAGE_PARTS_SQL,):
        assert " AS rows" not in sql and " AS marks" not in sql


def test_storage_probe_keeps_the_parts_when_view_refreshes_is_refused(monkeypatch) -> None:
    class _Res:
        def __init__(self, rows: list[Any]) -> None:
            self.result_rows = rows

    class _Sync:
        def query(self, sql: str, parameters: dict[str, Any] | None = None) -> _Res:
            if "system.view_refreshes" in sql:
                raise RuntimeError("Code: 497. Not enough privileges")
            assert parameters == {"tables": list(otel_probes.STORAGE_TABLES)}
            return _Res([("memory_embeddings", 23, 5, 0, 936_852, 3_697, 1)])

    monkeypatch.setattr(otel_probes, "_probe_client", lambda: _Sync())
    s = otel_probes._probe_storage()
    assert s["storage_patch_parts"] == [(0.0, {"loom.table": "memory_embeddings"})]
    assert "storage_view_refresh_scheduled" not in s


def test_storage_probe_reads_how_far_the_sli_rollup_trails(monkeypatch) -> None:
    class _Res:
        def __init__(self, rows: list[Any]) -> None:
            self.result_rows = rows

    class _Sync:
        def __init__(self, lag_rows: list[Any]) -> None:
            self.lag_rows = lag_rows

        def query(self, sql: str, parameters: dict[str, Any] | None = None) -> _Res:
            if sql == otel_probes._SLI_MISSED_SQL:
                return _Res([(3,)])
            if sql == otel_probes._COST_MISSED_SQL:
                return _Res([(2,)])
            if sql == otel_probes._SPEND_MISSED_SQL:  # an aggregate: always one row
                return _Res([(0,)])
            if "loom_telemetry.sli_minute" in sql:
                return _Res(self.lag_rows)
            return _Res([])

    monkeypatch.setattr(otel_probes, "_probe_client", lambda: _Sync([(3725.5,)]))
    series = otel_probes._probe_storage()
    assert series["sli_rollup_lag_s"] == [(3725.5, {})]
    assert series["sli_rollup_missed_rows"] == [(3.0, {})]
    assert series["cost_rollup_missed_rows"] == [(2.0, {})]
    # No sentinel yet (a rollup that never ran): no point, not a huge lag.
    monkeypatch.setattr(otel_probes, "_probe_client", lambda: _Sync([]))
    series = otel_probes._probe_storage()
    assert "sli_rollup_lag_s" not in series and "sli_rollup_missed_rows" not in series


def test_storage_gauges_registered_only_with_a_probe_and_attributed_by_table() -> None:
    meter = _Meter()
    metrics_gauges.register_state_gauges(meter, ch_probe=dict)
    assert not any(n.startswith("loom.ch.table.") for n in meter.gauges)

    series = {
        "storage_rows_per_mark": [(3600.4, {"loom.table": "memory_term_freq"})],
        "storage_view_refresh_scheduled": [(1.0, {"loom.view": "agent_cost_rollup_refresh"})],
    }
    meter = _Meter()
    metrics_gauges.register_state_gauges(meter, ch_probe=dict, storage_probe=lambda: series)
    for name in (
        "loom.ch.table.rows_per_mark",
        "loom.ch.table.active_parts",
        "loom.ch.table.wide_parts",
        "loom.ch.table.patch_parts",
        "loom.ch.table.bytes_on_disk",
        "loom.ch.view_refresh.scheduled",
        "loom.ch.view_refresh.age_s",
        "loom.sli.rollup_lag_s",
        "loom.sli.rollup_missed_rows",
        "loom.cost.rollup_missed_rows",
    ):
        assert name in meter.gauges, name
    assert "index_granularity = 256" in meter.descriptions["loom.ch.table.rows_per_mark"]
    # stale-while-revalidate: empty before the first refresh lands, never 0
    obs: list[Any] = meter.gauges["loom.ch.table.rows_per_mark"](None)
    assert obs == []
    deadline = time.monotonic() + 15.0
    while not obs and time.monotonic() < deadline:
        time.sleep(0.02)
        obs = meter.gauges["loom.ch.table.rows_per_mark"](None)
    (o,) = obs
    assert o.value == 3600.4 and o.attributes == {"loom.table": "memory_term_freq"}
    # a series the probe did not return stays silent (no observation)
    assert meter.gauges["loom.ch.table.patch_parts"](None) == []


def test_state_gauge_probes_name_every_probe_once() -> None:
    probes = otel_probes._state_gauge_probes()
    assert set(probes) == {
        "ch_probe",
        "code_probe",
        "storage_probe",
        "agent_trusts_probe",
        "index_cache_probe",
        "slack_follow_probe",
    }
    # The censuses are wrapped to run where the lease is held.
    assert probes["storage_probe"].__wrapped__ is otel_probes._probe_storage
    assert probes["agent_trusts_probe"].__wrapped__ is otel_probes._probe_agent_trusts
    assert probes["index_cache_probe"].__wrapped__ is otel_probes._probe_index_cache
    # every key is a parameter of the registrar
    import inspect

    params = inspect.signature(metrics_gauges.register_state_gauges).parameters
    assert set(probes) <= set(params)


def test_ttl_cache_never_fetched_is_due_on_a_young_host(monkeypatch) -> None:
    """monotonic() below the TTL must not stop the
    first refresh (a fresh container; a 15-minute cache)."""
    calls: list[int] = []
    cache = metrics_gauges._TTLCache(900.0, lambda: calls.append(1) or {"k": 1})
    monkeypatch.setattr(metrics_gauges.time, "monotonic", lambda: 5.0)
    assert cache.get() is None  # first call starts the refresh
    deadline = time.time() + 5.0
    while not calls and time.time() < deadline:
        time.sleep(0.01)
    assert calls == [1]
