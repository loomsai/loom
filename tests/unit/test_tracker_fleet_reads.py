"""Every statement over a snapshot table reads its current rows, and each fleet read says
what it counted: the instances a release runs on, the capped instances and a customer's
instances count each instance once, from its latest snapshot, and leave out retired and
non-production ones. A source that cannot tell a retired instance does not provide them;
one without an environment column counts every environment and says so."""

from __future__ import annotations

import re
from typing import Any

import pytest

import server.tracker.app.router as router
from server.tracker.domain import catalogue as cat
from server.tracker.domain import contract as rc
from server.tracker.domain import mapping as m
from server.tracker.domain.columns import INSTANCES
from server.tracker.domain.current import RETIRED_STATES, retired_from_state
from server.tracker.domain.scope import settings_held
from server.tracker.store.source import TrackerSource, base, contract_reports
from tests.unit import _tracker_statements as h
from tests.unit.test_tracker_sources import _full_schema

PRIV = "tracker-fleet"
SNAPSHOTS = (INSTANCES, "component_risk_snapshot", "release_health_snapshot")
# Each reader of a snapshot table, with its arguments after (org, namespace)
READS: dict[str, h.Call] = {
    "version_exposure": ((), {"version": "3.4."}),
    "version_limits": ((), {"version": "3.4"}),
    "customer_state": ((), {"org_name": "Example Corp"}),
    "component_risk_latest": ((["Widgets"],), {}),
    "test_gap_components": ((), {}),
    "release_items": (("3.4",), {}),
}


@pytest.fixture(autouse=True)
def _namespace(monkeypatch: pytest.MonkeyPatch):
    h.configure(
        monkeypatch,
        {
            PRIV: {
                "repos": [h.REPO],
                "restricted": True,
                "audience": {"containers": [h.INCIDENTS, h.ESCALATIONS], "values": ["acme"]},
            }
        },
    )
    contract_reports.reset_for_tests()
    yield
    contract_reports.reset_for_tests()


def _report(**drop: tuple[str, ...]) -> rc.ContractReport:
    """A source with every column the statements read, less the `drop` columns of each
    table, its report cached as the source's."""
    described = _full_schema()
    for table, cols in drop.items():
        for col in cols:
            del described[table][col]
    report = rc.diff(h.SOURCE, h.DATABASE, described)
    contract_reports.mark_for_tests(h.SOURCE, report)
    return report


async def _read(monkeypatch: pytest.MonkeyPatch, reader: str) -> tuple[list[h.Captured], Any]:
    """The statements `reader` sends on the namespace, and what it answered."""
    gate = h.RecordingGate({PRIV})
    monkeypatch.setattr(base, "_gate", gate)
    h.src.reset_cache_for_tests()
    args, kwargs = READS[reader]
    out = await getattr(TrackerSource(h.ORG, PRIV), reader)(h.ORG, PRIV, *args, **kwargs)
    return gate.statements, out


# Each template's step parameters, after the version most of them take
_PARAMS: dict[str, dict[str, Any]] = {
    "customer_state": {"org_name": "Example Corp"},
    "test_gaps": {},
}


async def _section(
    monkeypatch: pytest.MonkeyPatch, template: str, respond: h.Respond = h.plausible_rows
) -> router.Section:
    gate = h.RecordingGate({PRIV}, respond=respond)
    monkeypatch.setattr(base, "_gate", gate)
    h.src.reset_cache_for_tests()
    params = _PARAMS.get(template, {"version": "3.4"})
    step = cat.Step(template, {**params, "limit": 10}, "")
    sec = await router._run_step(TrackerSource(h.ORG, PRIV), h.ORG, PRIV, step, True)
    assert gate.statements == [] or sec.status != "not_provided"
    return sec


@pytest.mark.asyncio
async def test_every_snapshot_statement_reads_the_current_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _report()
    for reader in READS:
        statements, _ = await _read(monkeypatch, reader)
        over = [c for c in statements if any(f"{h.DATABASE}.{t}" in c.sql for t in SNAPSHOTS)]
        assert over, reader
        for c in over:
            assert "FROM (SELECT _k AS" in c.sql and "FINAL" not in c.sql.split("_k AS")[1]
            assert c.params["cur_window"] in (7, 365), reader


@pytest.mark.asyncio
async def test_a_fleet_read_matches_the_version_and_says_what_it_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _report()
    statements, out = await _read(monkeypatch, "version_exposure")
    assert {c.params["v"] for c in statements} == {"3.4"} and out["version"] == "3.4"
    assert all(
        "(clickhouse_version = {v:String} OR startsWith(clickhouse_version, "
        "concat({v:String}, '.')))" in c.sql
        for c in statements
    )
    # retired and non-production rows are left out on each instance's latest row
    assert all("IN {cur_keep:Array(String)}" in c.sql for c in statements)
    assert {tuple(c.params["cur_keep"]) for c in statements} == {("production",)}
    assert out["counted"] == {
        "latest_per": "instance_id",
        "window_days": 7,
        "retired": "left out",
        "environments": ["production"],
    }
    assert "snapshot_at" in out and "snapshot" not in out
    _, rows = await _read(monkeypatch, "version_limits")
    assert rows and all(r["counted"] == out["counted"] and "snapshot_at" in r for r in rows)
    _, state = await _read(monkeypatch, "customer_state")
    assert state["instances"]["counted"] == out["counted"]
    assert "snapshot_at" in state["instances"]


@pytest.mark.asyncio
async def test_the_instance_reads_group_only_the_instances_their_predicate_matches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before it picks each instance's latest row, every instance statement narrows the
    instances to those with a row in the window that its version, cap or customer
    predicate matches, and it applies the predicate again on the latest row."""
    _report()
    keys = f"instance_id IN (SELECT instance_id FROM {h.DATABASE}.{INSTANCES} WHERE "
    predicates = {
        "version_exposure": "startsWith(clickhouse_version, concat({v:String}, '.'))",
        "version_limits": "has_version_limit = 1",
        "customer_state": "hasAnyTokens(org_name, {t0:Array(String)})",
    }
    for reader, predicate in predicates.items():
        statements, _ = await _read(monkeypatch, reader)
        over = [c.sql for c in statements if f"{h.DATABASE}.{INSTANCES}" in c.sql]
        assert over, reader
        for sql in over:
            grouped, latest = sql.split(" GROUP BY instance_id)", 1)
            assert predicate in grouped.split(keys, 1)[1] and predicate in latest, reader


@pytest.mark.asyncio
async def test_the_instance_reads_run_under_the_range_scan_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Each instance statement scans every row in the window to find the instances it
    counts, and again to read their latest rows: a range scan, never held to a point
    read's budget."""
    _report()
    budgets: dict[str, int | None] = {}
    rows = base.SourceBase._rows

    async def _rows(self: Any, tag: str, sql: str, params: Any, **kw: Any) -> Any:
        budgets[tag] = kw.get("budget_ms")
        return await rows(self, tag, sql, params, **kw)

    monkeypatch.setattr(base.SourceBase, "_rows", _rows)
    for reader in ("version_exposure", "version_limits", "customer_state"):
        await _read(monkeypatch, reader)
    instance_tags = ("exposure_totals", "exposure_tiers", "exposure_orgs", "version_limits")
    text = base.SourceBase._text_budget()
    assert {budgets[t] for t in (*instance_tags, "customer_instances")} == {text}


@pytest.mark.asyncio
async def test_risk_and_test_gap_rows_say_when_and_what_they_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _report()
    risk_sql, risk = await _read(monkeypatch, "component_risk_latest")
    gaps_sql, gaps = await _read(monkeypatch, "test_gap_components")
    rows = [*risk.values(), *gaps]
    assert rows and all(r["counted"] == {"latest_per": "component", "window_days": 7} for r in rows)
    # each selects the key's latest snapshot time itself, beside its date
    selected = [c.sql.split("FROM (SELECT _k")[0] for c in risk_sql + gaps_sql]
    assert selected and all(re.search(r"[,\s]snapshot_at[,\s]", head) for head in selected)


@pytest.mark.asyncio
async def test_an_empty_read_over_current_rows_says_what_it_counted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stalled snapshot pipeline answers empty: the section has no row to say what it
    counted, so it says it itself, in its answer and in its line. A release no current
    instance runs is counted as none, never as a window without a snapshot."""
    _report()
    sec = await _section(monkeypatch, "test_gaps", h.no_rows)
    assert sec.status == "empty"
    assert sec.as_dict()["counted"] == {"latest_per": "component", "window_days": 7}
    assert router.render_lines(router.TrackerAnswer(intent="", anchors={}, sections=[sec])) == [
        "Components by untested-bug ratio: none (searched test_gaps; counted: latest per "
        "component in 7 days)."
    ]
    sec = await _section(monkeypatch, "version_limits", h.no_rows)
    assert sec.status == "empty" and sec.counted["latest_per"] == "instance_id"
    sec = await _section(monkeypatch, "version_exposure", h.no_rows)
    lines = router.render_lines(router.TrackerAnswer(intent="", anchors={}, sections=[sec]))
    assert sec.status == "served" and "counted" not in sec.as_dict()
    assert lines == [
        "Release 3.4: 0 instance(s) (0 running) across 0 org(s); counted: latest per "
        "instance_id in 7 days, retired left out, environments production or unset."
    ]


@pytest.mark.asyncio
async def test_without_an_environment_column_every_environment_counts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = _report(**{INSTANCES: ("environment",)})
    assert not report.tier_applies(INSTANCES)
    statements, out = await _read(monkeypatch, "version_exposure")
    assert not any("cur_keep:Array" in c.sql for c in statements)
    assert out["counted"]["environments"] == "any (the source has no environment column)"
    assert report.current()[INSTANCES].endswith(
        "environments any (the source has no environment column)"
    )


@pytest.mark.asyncio
async def test_a_state_column_stands_in_for_is_retired(monkeypatch: pytest.MonkeyPatch) -> None:
    report = _report(**{INSTANCES: ("is_retired",)})
    assert report.has_column(INSTANCES, "is_retired")
    assert report.aliased[INSTANCES]["is_retired"] == retired_from_state("state")
    statements, _ = await _read(monkeypatch, "version_exposure")
    expr = f"{retired_from_state('state')} AS is_retired"
    assert all(expr in c.sql for c in statements)
    # a stopped instance resumes on the same version: it is not retired
    assert "stopped" not in RETIRED_STATES


@pytest.mark.asyncio
async def test_a_source_that_cannot_tell_a_retired_instance_does_not_provide_the_fleet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Neither `is_retired` nor `state`: no instance's current row can be told retired, so
    the fleet templates answer `not_provided` naming the column, read nothing, and
    readiness says the same. The customer's instances are a part left out."""
    report = _report(**{INSTANCES: ("is_retired", "state")})
    retired = f"{INSTANCES}.is_retired"
    for template in ("version_exposure", "version_limits"):
        sec = await _section(monkeypatch, template)
        assert (sec.status, sec.lacking) == ("not_provided", [retired]), template
    sec = await _section(monkeypatch, "customer_state")
    assert sec.parts_not_provided["instances"] == [retired, f"{INSTANCES}.state"]
    readiness = {r["template"]: r for r in cat.readiness(report, settings_set=settings_held())}
    assert readiness["version_exposure"]["not_provided"] == [retired]
    assert readiness["version_limits"]["not_provided"] == [retired]


@pytest.mark.asyncio
async def test_a_source_without_a_snapshot_time_does_not_provide_the_snapshot_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _report(**{INSTANCES: ("snapshotted_at",)})
    sec = await _section(monkeypatch, "version_exposure")
    assert (sec.status, sec.lacking) == ("not_provided", [f"{INSTANCES}.snapshotted_at"])


@pytest.mark.asyncio
async def test_an_empty_version_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _report()
    gate = h.RecordingGate({PRIV})
    monkeypatch.setattr(base, "_gate", gate)
    out = await TrackerSource(h.ORG, PRIV).version_exposure(h.ORG, PRIV, version=" . ")
    assert out == {} and gate.statements == []


def test_a_mapped_state_derives_is_retired() -> None:
    live = {"acme.fleet": {"id": "UInt64", "status": "LowCardinality(String)", "seen": "DateTime"}}
    mapping = m.parse(
        {
            "tables": {
                INSTANCES: {
                    "source": "acme.fleet",
                    "columns": {"instance_id": "id", "state": "status", "snapshotted_at": "seen"},
                }
            }
        }
    )
    assert mapping is not None
    chk = m.check(mapping, "acme", live)
    assert "is_retired" not in chk.defaulted[INSTANCES]
    assert "environment" in chk.defaulted[INSTANCES]
    sql = m.table_sql(INSTANCES, mapping.tables[INSTANCES], "acme", live, final=False)
    assert "toUInt8(lower(toString(ifNull(`status`, ''))) IN" in sql
