"""deploy/dashboards/code_plane.json is the source a HyperDX board is rebuilt
from: every tile has a unique id, a known source and a time-bounded query
(an unbounded tile scans the whole OTel table on every refresh), every
alert states its condition and its reason, every metric a tile reads is
registered, and the code-tier tiles compute their rules on clickhouse-local."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from tests.unit.clickhouse_local import CLICKHOUSE, run

SPEC = Path(__file__).resolve().parents[2] / "deploy" / "dashboards" / "code_plane.json"
_TIME_BOUND = re.compile(
    r"\b(?:\w+\.)?(?:TimeUnix|Timestamp|ts)\s*>\s*now\(\)\s*-\s*INTERVAL\s+\d+\s+(?:MINUTE|HOUR|DAY)\b"
)
_TABLES = {
    "metrics": re.compile(r"\bFROM default\.otel_metrics_(?:gauge|sum|histogram)\b"),
    "traces": re.compile(r"\bFROM default\.otel_traces\b"),
    "sql": re.compile(r"\bFROM loom\.\w+"),
}


def _tiles() -> list[dict]:
    return json.loads(SPEC.read_text(encoding="utf-8"))["tiles"]


def test_tile_ids_are_unique() -> None:
    ids = [t["id"] for t in _tiles()]
    assert len(ids) == len(set(ids))


def test_every_tile_reads_its_declared_source_within_a_time_window() -> None:
    for t in _tiles():
        assert t["source"] in _TABLES, t["id"]
        assert _TABLES[t["source"]].search(t["sql"]), t["id"]
        assert _TIME_BOUND.search(t["sql"]), f"{t['id']}: no time bound"


def test_request_tiles_count_call_roots() -> None:
    # The request span a call runs under is a root too, so `ParentSpanId = ''`
    # would count every call twice.
    for t in _tiles():
        assert "ParentSpanId = ''" not in t["sql"], t["id"]
    errors = next(t["sql"] for t in _tiles() if t["id"] == "errors")
    assert "SpanAttributes['loom.call.root'] = 'true'" in errors
    assert "SpanAttributes['loom.call.outcome'] AS outcome" in errors


def test_every_alert_names_its_condition_and_reason() -> None:
    alerts = [t["alert"] for t in _tiles() if "alert" in t]
    assert alerts
    for a in alerts:
        assert a["name"] and a["condition"] and a["why"], a


def test_tiers_failing_alert_names_every_kind_that_pages() -> None:
    """The failing-tiers tile's why and the runbook's `LoomCodeTiersFailing` row name each
    kind the alert counts: every kind not the tenant's."""
    from server.code.domain.index import tier_health

    why = next(t["alert"]["why"] for t in _tiles() if t["id"] == "tiers_failing")
    runbook = (SPEC.parents[2] / "docs" / "operations" / "monitoring.md").read_text()
    row = next(line for line in runbook.splitlines() if "[`LoomCodeTiersFailing`]" in line)
    for kind, owner in tier_health.OWNER_BY_KIND.items():
        if owner != "tenant":
            assert re.search(rf"\b{kind}\b", why), kind
            assert f"`{kind}`" in row, kind


def _gauge_ddl() -> str:
    text = (SPEC.parents[2] / "schemas" / "otel" / "clickstack_otel_tables.sql").read_text()
    start = text.index("CREATE TABLE IF NOT EXISTS default.otel_metrics_gauge (")
    return text[start : text.index(";", start)]


def _point(name: str, value: float, inst: str, seconds_ago: int, **attrs: str) -> str:
    pairs = ", ".join(f"'{k}', '{v}'" for k, v in sorted(attrs.items()))
    return (
        f"('{name}', {value}, map({pairs}), map('service.instance.id', '{inst}'), "
        f"now64(9) - INTERVAL {seconds_ago} SECOND)"
    )


def _rule_values(tile_id: str, points: list[str]) -> dict[str, float]:
    """The last bucket's value per tier of the tile, over `points`."""
    insert = (
        "INSERT INTO default.otel_metrics_gauge "
        "(MetricName, Value, Attributes, ResourceAttributes, TimeUnix) VALUES " + ", ".join(points)
    )
    tile = next(t for t in _tiles() if t["id"] == tile_id)
    rows = run([_gauge_ddl(), insert], tile["sql"])
    last = max(r["t"] for r in rows)
    value = next(k for k in rows[0] if k not in ("t", "tier"))
    return {r.get("tier", ""): float(r[value]) for r in rows if r["t"] == last}


@pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")
def test_the_code_tier_tiles_compute_their_rules_over_the_fleet_counts() -> None:
    """Each alerting code-tier tile takes each series' last point, sums kind, owner and
    severity within an instance, the max over instances, and reads its share only past
    the entry and org floors; a tenant-owned failure counts nowhere."""
    counts = {
        "loom.code.tier_entries": 100,
        "loom.code.tier_orgs": 10,
        "loom.code.tiers_measured": 90,
        "loom.code.tiers_behind_orgs": 4,
        "loom.code.tiers_failing_orgs": 3,
    }
    points = [_point(n, v, "a", 30, tier=t) for n, v in counts.items() for t in ("clang", "go")]
    points += [
        _point("loom.code.tiers_behind", 2, "a", 60, tier="clang"),  # an older point
        _point("loom.code.tiers_behind", 9, "a", 30, tier="clang"),
        _point("loom.code.tiers_behind", 3, "b", 30, tier="clang"),  # the max wins
        _point("loom.code.tiers_behind", 4, "a", 30, tier="go"),  # under the entry floor
    ]
    behind = _rule_values("tiers_behind", points)
    assert behind == {"clang": 0.1, "go": 0.0}

    failing = [
        ("disk", "operator", "warn", 3),
        ("network", "shared", "error", 3),
        ("cmake", "tenant", "warn", 50),
    ]
    points += [
        _point("loom.code.tiers_failing", n, "a", 30, tier="clang", kind=k, owner=o, severity=s)
        for k, o, s, n in failing
    ]
    assert _rule_values("tiers_failing", points)["clang"] == 0.06


def test_every_code_metric_a_tile_reads_is_registered() -> None:
    """A tile over a metric no build registers reads no data and its alert never fires."""
    from server.observability import metrics_gauges
    from tests.unit.test_code_state_gauges import _Meter

    meter: Any = _Meter()
    metrics_gauges.register_state_gauges(meter, ch_probe=dict, code_probe=dict)
    named = {
        m
        for t in _tiles()
        if t["source"] == "metrics"
        for m in re.findall(r"'(loom\.(?:code|memory)\.[a-z_.]+)'", t["sql"])
    }
    assert named and named <= set(meter.gauges), named - set(meter.gauges)


def test_the_alerting_code_tiles_use_the_charts_default_floors_and_ratios() -> None:
    """Each alerting code-tier tile computes its PrometheusRule at the chart's defaults,
    and the replaced alerts are named only in the step that deletes them."""
    import yaml

    values = yaml.safe_load((SPEC.parents[2] / "deploy/helm/loom/values.yaml").read_text())
    r = values["alerts"]["prometheusRule"]
    ratios = {
        "tiers_behind": r["codeTierBehindRatio"],
        "tier_lags_unmeasured": r["codeTierUnmeasuredRatio"],
        "tiers_failing": r["codeTierFailingRatio"],
        "entries_with_stale_files": r["codeTierBehindRatio"],
    }
    tiles = {t["id"]: t for t in _tiles()}
    for tile_id, ratio in ratios.items():
        sql, condition = tiles[tile_id]["sql"], tiles[tile_id]["alert"]["condition"]
        assert f">= {r['codeTierMinEntries']}" in sql, tile_id
        assert condition.split(" for ")[0].endswith(f"> {ratio}"), tile_id
        if tile_id != "entries_with_stale_files":
            assert f"least(orgs, {r['codeTierFailingMinOrgs']})" in sql, tile_id
    text = SPEC.read_text(encoding="utf-8")
    spec = json.loads(text)
    for old in ("code index stale", "compiler tier stale", "code tier lag", "code tier failing"):
        assert old in spec["_about"] and text.count(f"'{old}'") == 1, old
