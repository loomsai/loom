"""The tracker ask world binds memory.ask's code namespace to its tracker and serves the
source it is given as that tracker's reads."""

from __future__ import annotations

import pytest

from server.settings import settings
from server.tracker.domain.errors import TrackerUnavailable
from tests.unit.tracker_ask_world import CODE_NS, ORG, QA, RouteSource, ask_input
from tests.unit.tracker_ask_world import wired as wired  # the fixture


async def test_the_code_namespace_is_bound_to_the_tracker_and_reads_the_source(wired) -> None:
    from server.tracker.app import binding
    from server.tracker.app.source import tracker_source

    src = wired(RouteSource(flaky=[{"number": 1}], release=[{"item_ref": "r#5"}]))
    assert settings.memory_ask_code_namespace == CODE_NS
    assert await binding.authorized_tracker_namespace(ORG, CODE_NS) == QA
    assert await binding.authorized_tracker_namespace(ORG, "other") == ""
    assert tracker_source(ORG, QA) is src
    assert await src.flaky_issues_matching(ORG, QA, "t") == [{"number": 1}]
    assert await src.release_items(ORG, QA, "26.3") == [{"item_ref": "r#5"}]
    assert await src.component_risk_latest(ORG, QA, ["Keeper"]) == {}


async def test_a_tracker_that_is_down_raises_on_its_flaky_read() -> None:
    with pytest.raises(TrackerUnavailable):
        await RouteSource(down=True).flaky_issues_matching(ORG, QA, "t")


def test_the_input_names_no_code_namespace_unless_told() -> None:
    assert (ask_input().org, ask_input().code_namespace) == (ORG, "")
    assert ask_input(code_namespace="c").code_namespace == "c"
