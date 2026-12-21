"""Live-search limits are admin limits: each has a floor, a raised value is served, and
each is read at call time, so a change applies without a restart."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from server.settings import Settings
from server.settings._live import is_live
from server.settings.catalog import KnowledgeSettings, LiveSettings


@pytest.mark.parametrize(
    ("name", "default", "raised", "below"),
    [
        ("knowledge_live_search_timeout_s", 5.0, 20.0, 0),
        ("knowledge_live_search_timeout_max_s", 30.0, 600.0, 0.5),
        ("knowledge_live_search_max_sources", 16, 64, 0),
        ("knowledge_live_search_max_hits", 100, 500, 0),
        ("knowledge_live_search_response_max_bytes", 1024 * 1024, 8 * 1024 * 1024, 0),
        ("knowledge_live_search_max_items", 4, 32, 0),
        ("knowledge_live_search_max_ancestors", 3, 8, -1),
    ],
)
def test_live_search_limits_take_raised_values_above_their_floor(
    name: str, default: int | float, raised: int | float, below: int | float
) -> None:
    assert getattr(KnowledgeSettings(), name) == default
    extra = {"knowledge_live_search_timeout_max_s": 600.0} if name.endswith("timeout_s") else {}
    assert getattr(KnowledgeSettings.model_validate({name: raised, **extra}), name) == raised
    with pytest.raises(ValidationError) as caught:
        KnowledgeSettings.model_validate({name: below})
    assert caught.value.errors()[0]["loc"] == (name,)
    assert is_live(Settings.model_fields[name])


@pytest.mark.parametrize(
    ("name", "default", "below"),
    [
        ("live_legs_in_flight_per_org", 32, 0),
        ("live_breaker_failures", 3, 0),
        ("live_breaker_cooldown_s", 60.0, 0.5),
        ("live_leg_min_ms", 200, -1),
    ],
)
def test_broker_settings_are_live_with_a_floor(name: str, default: float, below: float) -> None:
    assert getattr(LiveSettings(), name) == default
    with pytest.raises(ValidationError):
        LiveSettings.model_validate({name: below})
    assert is_live(Settings.model_fields[name])
