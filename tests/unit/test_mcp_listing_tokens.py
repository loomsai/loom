"""Every `tools/list` answer records its estimated size in `loom.mcp.listing_tokens`,
labelled by the toolset and schema profile the listing resolved, never by the raw
query string."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

import server.transport.mcp as mcp
from server.code.domain.scope import reset_code_scope, set_code_scope
from server.core import diagnostics
from server.observability import metrics
from server.observability.token_estimate import estimate_value
from server.settings import settings


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[tuple[float, dict[str, Any]]] = []

    def record(self, value: float, attributes: dict[str, Any] | None = None) -> None:
        self.calls.append((value, dict(attributes or {})))


@pytest.fixture
def points(monkeypatch: pytest.MonkeyPatch) -> list[tuple[float, dict[str, Any]]]:
    recorder = _Recorder()
    monkeypatch.setattr(metrics, "_listing_tokens", recorder)
    monkeypatch.setattr(settings, "mcp_toolset", "core")
    monkeypatch.setattr(settings, "mcp_schema_profile", "standard")
    monkeypatch.setattr(settings, "mcp_code_tools", False)
    return recorder.calls


def _listed(method: str, toolset: str | None = None, profile: str | None = None) -> Any:
    return asyncio.run(mcp._list_result(method, toolset, profile))


def test_one_listing_records_one_point_of_its_estimated_size(points) -> None:
    tools = _listed("tools/list")["tools"]
    assert points == [
        (
            estimate_value(tools, item_kind="tool_definition"),
            {"toolset": "core", "profile": "standard", "plane": ""},
        )
    ]
    assert points[0][0] > 0


def test_a_union_is_labelled_by_its_sorted_parts(points) -> None:
    _listed("tools/list", "tracker+coding")
    _listed("tools/list", "Coding tracker")
    assert [attrs["toolset"] for _, attrs in points] == ["coding+tracker", "coding+tracker"]


def test_an_unknown_toolset_or_profile_reads_as_the_configured_one(
    points, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "mcp_toolset", "atomic")
    monkeypatch.setattr(settings, "mcp_schema_profile", "compact")
    _listed("tools/list", "no-such-toolset", "no-such-profile")
    assert points[0][1] == {"toolset": "atomic", "profile": "compact", "plane": ""}


def test_the_profile_is_the_resolved_one(points) -> None:
    _listed("tools/list", "coding", "full")
    _listed("tools/list", "all", "compact")
    assert [attrs for _, attrs in points] == [
        {"toolset": "coding", "profile": "full", "plane": ""},
        {"toolset": "all", "profile": "compact", "plane": ""},
    ]
    # A compact listing is smaller than the full one of the same roster.
    _listed("tools/list", "all", "full")
    assert points[1][0] < points[2][0]


def test_a_compact_coding_listing_is_labelled_by_its_plane(points) -> None:
    _listed("tools/list", "coding", "compact")
    token = set_code_scope("acme/widgets")
    try:
        _listed("tools/list", "coding", "compact")
    finally:
        reset_code_scope(token)
    assert [attrs["plane"] for _, attrs in points] == ["", "code"]
    # Bound to a repository, the listing holds the code tools alone.
    assert points[1][0] < points[0][0]


def test_a_dropped_point_walks_no_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    walks: list[Any] = []
    monkeypatch.setattr(metrics, "estimate_value", lambda *args, **_: walks.append(args) or 0)

    def record() -> None:
        metrics.record_listing_tokens(toolset="core", profile="standard", plane="", tools=[])

    monkeypatch.setattr(metrics, "_listing_tokens", None)
    record()
    monkeypatch.setattr(metrics, "_listing_tokens", _Recorder())
    with diagnostics.private_work():
        record()
    assert walks == []
    record()
    assert len(walks) == 1


def test_prompt_and_resource_listings_record_nothing(points) -> None:
    _listed("prompts/list")
    _listed("resources/list")
    assert points == []


def test_a_raising_instrument_does_not_fail_the_listing(monkeypatch: pytest.MonkeyPatch) -> None:
    class _Broken:
        def record(self, *_: Any, **__: Any) -> None:
            raise RuntimeError("exporter down")

    monkeypatch.setattr(metrics, "_listing_tokens", _Broken())
    assert _listed("tools/list")["tools"]


def test_the_histogram_is_made_with_listing_sized_buckets(monkeypatch: pytest.MonkeyPatch) -> None:
    made: dict[str, dict[str, Any]] = {}

    class _Meter:
        def create_counter(self, **kwargs: Any) -> Any:
            return _Instrument()

        def create_histogram(self, **kwargs: Any) -> Any:
            made[kwargs["name"]] = kwargs
            return _Instrument()

    class _Instrument:
        def add(self, *_: Any, **__: Any) -> None: ...

        def record(self, *_: Any, **__: Any) -> None: ...

    # Every instrument the cost group makes goes back after the test.
    for name in (
        "_op_cost",
        "_op_tokens",
        "_tracker_sections",
        "_tracker_section_ms",
        "_llm_fallback",
        "_llm_response_cache",
        "_budget_backoff_served",
        "_budget_unverified",
        "_listing_tokens",
    ):
        monkeypatch.setattr(metrics, name, getattr(metrics, name))
    metrics._init_cost_instruments(_Meter())
    listing = made["loom.mcp.listing_tokens"]
    assert listing["unit"] == "{token}"
    assert "Estimated" in listing["description"]
    bounds = listing["explicit_bucket_boundaries_advisory"]
    assert list(bounds) == sorted(bounds) and bounds[-1] > 10_000
