"""A source without release_health_snapshot, or with only its minimum columns,
answers the release blockers alone: the read names no table the source lacks
and claims no count it reads as a default."""

from __future__ import annotations

import pytest

import server.tracker.app.contract as ct
import server.tracker.store.source as src
import server.tracker.store.source.qa_intel as qi
from server.tracker.domain import contract as rc
from server.tracker.store.source import contract_reports as reports
from tests.unit.test_tracker_contract_aliases import minimum
from tests.unit.test_tracker_source import ORG, PUB, REPO, _cfg, _Upstream  # noqa: F401
from tests.unit.test_tracker_sources import _full_schema

_HEALTH = {"latest_per": "release_version", "window_days": 365}


async def _release_sql(monkeypatch, report: rc.ContractReport) -> str:
    """The statement a release read sends on a source whose cached report is `report`."""
    up = _Upstream([])
    monkeypatch.setattr(qi, "query_rows", up)
    reports.mark_for_tests("qa", report)
    src.reset_cache_for_tests()
    rel = await src.TrackerSource(ORG, PUB).release_items(ORG, PUB, "26.3")
    sql, params, _ = up.calls[-1]
    assert "release_items FINAL" in sql
    # the health row's current-state window is bound only when the row is read, and a
    # release without a current snapshot then has a health row of what was counted
    read = "_k AS release_version" in sql
    assert params == {"v": "26.3", "repos": [REPO], **({"cur_window": 365} if read else {})}
    assert rel == (
        [{"item_kind": "health", "item_ref": "health", "counted": _HEALTH}] if read else []
    )
    return sql


@pytest.mark.asyncio
async def test_missing_health_table_drops_only_the_health_row(monkeypatch) -> None:
    described = _full_schema()
    del described["release_health_snapshot"]
    sql = await _release_sql(monkeypatch, rc.diff("qa", "qa_intelligence", described))
    assert "release_health_snapshot" not in sql


@pytest.mark.asyncio
async def test_a_health_table_without_its_counts_drops_the_health_row(monkeypatch) -> None:
    """Counts the source lacks read 0, a health row that claims no open blocker."""
    described = _full_schema(release_health_snapshot=minimum("release_health_snapshot"))
    sql = await _release_sql(monkeypatch, rc.diff("qa", "qa_intelligence", described))
    assert "release_health_snapshot" not in sql


@pytest.mark.asyncio
async def test_present_or_mapped_health_table_is_still_read(monkeypatch) -> None:
    sql = await _release_sql(monkeypatch, rc.diff("qa", "qa_intelligence", _full_schema()))
    assert "FROM qa_intelligence.release_health_snapshot" in sql
    # the release's latest snapshot in the window
    assert "FROM (SELECT _k AS release_version, _t AS snapshot_at" in sql
    mapped = rc.ContractReport(
        source="qa",
        database="qa_intelligence",
        mode="mapping",
        mapped={"release_health_snapshot": ("acme.health", "acme.health FINAL")},
    )
    assert "FROM acme.health" in await _release_sql(monkeypatch, mapped)


def _unchecked(monkeypatch, described: rc.Described) -> list[str]:
    """A source with no report yet, whose contract check reads `described`; returns the
    statements read, the check's own left out."""
    reports.reset_for_tests()
    src.reset_cache_for_tests()
    seen: list[str] = []

    async def _q(sql, params=None, *, credential="qa", **kw):
        if "system.columns" in sql:
            return [
                {"table": t, "name": c, "type": ty}
                for t, cols in described.items()
                for c, ty in cols.items()
            ]
        if sql.startswith("SELECT count() AS sampled, "):  # the check's feature samples
            return []
        seen.append(sql)
        return []

    monkeypatch.setattr(ct, "_enforce", True)
    monkeypatch.setattr(qi, "query_rows", _q)
    return seen


@pytest.mark.asyncio
async def test_an_unchecked_source_is_checked_before_the_health_row_is_decided(
    monkeypatch,
) -> None:
    """The first read after a boot has no report yet: its admission runs the check, so
    the health row is read where the source has its counts and left out where not."""
    for described, read in (
        (_full_schema(release_health_snapshot=minimum("release_health_snapshot")), False),
        (_full_schema(), True),
    ):
        seen = _unchecked(monkeypatch, described)
        await src.TrackerSource(ORG, PUB).release_items(ORG, PUB, "26.3")
        assert len(seen) == 1 and ("release_health_snapshot" in seen[0]) is read
