"""One factor behind every `behind` bound: a read's coverage and the catalogue card's
content clock move together when `knowledge_source_age_objective_factor` changes."""

from __future__ import annotations

import json
from datetime import timedelta

import pytest

from server.knowledge.app import catalog_stats, sync_health
from server.settings import settings
from tests.unit.catalog_stats_world import NOW, Stores, source
from tests.unit.catalog_stats_world import stores as stores  # the fixture

INTERVAL = 600


async def _both(stores: Stores) -> tuple[tuple[str, int | None], tuple[str, int]]:
    """(state, bound) of the source's coverage, judged as a read's coverage judges it
    (`sync_health.health_rows`, which reads the factor itself), and of the content clock a
    refresh writes."""
    src = source()
    states = {(src.namespace, src.name): {"detail": json.dumps(stores.detail)}}
    coverage = sync_health.health_rows([src], states, {}, NOW)[src.source_id]
    stores.newest = None
    stores.written.clear()
    await catalog_stats.refresh(src)
    content = stores.clocks()["clocks"]["content"]
    return (coverage.state, coverage.lag_bound_s), (content["state"], content["bound_s"])


async def test_factor_moves_card_and_coverage_together(
    stores: Stores, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "knowledge_source_sync_interval_seconds", INTERVAL)
    stores.detail = {"status": "ok", "last_synced_at": (NOW - timedelta(seconds=1500)).isoformat()}
    assert settings.knowledge_source_age_objective_factor == 3.0
    assert await _both(stores) == (("current", 1800), ("current", 1800))
    monkeypatch.setattr(settings, "knowledge_source_age_objective_factor", 2.0)
    assert await _both(stores) == (("behind", 1200), ("behind", 1200))
