"""The QA-intent route of memory.ask: a test, a release
minor next to a release word, or a component's risk is classified
deterministically; the answer is a record keyed to the tracker namespace; every
missing binding, unavailable source or empty record is None (unknown), and
the route is reached from the gh-items fallback when no number is named."""

from __future__ import annotations

from datetime import datetime

import pytest

import server.tracker.app.ask_route as r
from server.settings import settings
from tests.unit.tracker_ask_world import QA, RouteSource, ask_input
from tests.unit.tracker_ask_world import wired as wired  # the fixture


def test_classify_the_three_shapes_and_nothing_else() -> None:
    assert r.classify("is 02345_keeper_session flaky?") == ("flaky", "02345_keeper_session")
    assert r.classify("02345_keeper_session") == ("flaky", "02345_keeper_session")
    assert r.classify("is release 26.3 ready to ship? any blockers") == ("release", "26.3")
    assert r.classify("how risky is Keeper right now") == ("component", "Keeper")
    assert r.classify("open bugs in MergeTree") == ("component", "MergeTree")
    assert r.classify("what did PR #119663 change") == ("", "")
    assert r.classify("26.3 changed the default of max_threads") == ("", "")  # no release word


@pytest.mark.asyncio
async def test_flaky_question_answers_from_the_record(wired) -> None:
    wired(
        RouteSource(
            flaky=[
                {
                    "number": 9,
                    "title": "02345_keeper_session is flaky",
                    "state": "open",
                    "opened_at": datetime(2026, 9, 3),
                    "closed_at": None,
                },
                {
                    "number": 4,
                    "title": "Flaky 02345_keeper_session",
                    "state": "closed",
                    "opened_at": datetime(2026, 6, 1),
                    "closed_at": datetime(2026, 6, 9),
                },
            ]
        )
    )
    out = await r.qa_route_answer("is 02345_keeper_session flaky?", ask_input(), settings, [], "m")
    assert out is not None and out.source == "record" and not out.abstain
    assert out.answer.startswith("02345_keeper_session: known flaky — 1 open flaky-test issue of 2")
    assert "#9 (open, opened 2026-09-03)" in out.answer and "closed 2026-06-09" in out.answer
    assert out.memory_keys == [f"tracker_flaky:{QA}:02345_keeper_session"]


@pytest.mark.asyncio
async def test_release_and_component_shapes(wired) -> None:
    wired(
        RouteSource(
            release=[
                {
                    "item_kind": "blocker",
                    "item_ref": "ClickHouse/ClickHouse#5",
                    "status": "Blockers",
                    "issue_state": "OPEN",
                    "fix_version": "26.3.2",
                },
                {
                    "item_kind": "blocker",
                    "item_ref": "ClickHouse/ClickHouse#6",
                    "status": "Merged",
                    "issue_state": "CLOSED",
                    "fix_version": "",
                },
                {
                    "item_kind": "health",
                    "snapshot_date": datetime(2026, 9, 15).date(),
                    "open_blockers": 1,
                    "critical_untested": 2,
                    "total_items": 9,
                },
            ],
            risk={
                "Keeper": {
                    "snapshot_date": datetime(2026, 9, 15).date(),
                    "total_bugs": 40,
                    "open_bugs": 3,
                    "gap_ratio": 0.25,
                    "risk_score": 12.5,
                    "trend_delta": -0.05,
                }
            },
            issues=[
                {
                    "number": 7,
                    "title": "Keeper crash",
                    "severity_level": "critical",
                    "bisect_outcome": "CONVERGED",
                }
            ],
        )
    )
    out = await r.qa_route_answer(
        "is 26.3 ready to ship? blockers?", ask_input(), settings, [], "m"
    )
    assert out is not None and out.answer.startswith(
        "Release 26.3: 1 active blocker of 2 tracked items."
    )
    assert "ClickHouse/ClickHouse#5: blocker, open (fix version 26.3.2)" in out.answer
    assert "2 critical items shipped without a test" in out.answer
    out = await r.qa_route_answer("how risky is Keeper", ask_input(), settings, [], "m")
    assert (
        out is not None
        and "Keeper (risk snapshot 2026-09-15): 40 bugs in two years, 3 open" in out.answer
    )
    assert (
        "gap ratio 0.25" in out.answer
        and "#7 [critical, bisect CONVERGED] Keeper crash" in out.answer
    )
    assert out.memory_keys == [f"tracker_component:{QA}:Keeper"]


@pytest.mark.asyncio
async def test_a_component_or_release_without_a_current_snapshot_says_what_was_counted(
    wired,
) -> None:
    """The snapshot pipeline stopped: the reads have no current row, only what they
    counted. The answer says so beside what else it knows, and with nothing else known
    the route stays silent."""
    risk = {"Keeper": {"counted": {"latest_per": "component", "window_days": 7}}}
    health = {
        "item_kind": "health",
        "item_ref": "health",
        "counted": {"latest_per": "release_version", "window_days": 365},
    }
    blocker = {"item_kind": "blocker", "item_ref": "acme/widgets#5", "status": "Blockers"}
    issue = {"number": 7, "title": "Keeper crash", "severity_level": "critical"}
    wired(RouteSource(release=[blocker, health], risk=risk, issues=[issue]))
    out = await r.qa_route_answer(
        "is 26.3 ready to ship? blockers?", ask_input(), settings, [], "m"
    )
    assert out is not None and out.answer.endswith(
        "No health snapshot (counted: latest per release_version in 365 days)."
    )
    out = await r.qa_route_answer("how risky is Keeper", ask_input(), settings, [], "m")
    assert out is not None and out.answer.startswith(
        "Keeper: no risk snapshot (counted: latest per component in 7 days)."
    )
    wired(RouteSource(release=[health], risk=risk))
    assert await r.qa_route_answer("is 26.3 ready to ship?", ask_input(), settings, [], "m") is None
    assert await r.qa_route_answer("how risky is Keeper", ask_input(), settings, [], "m") is None


@pytest.mark.asyncio
async def test_absence_unbound_unavailable_and_off_are_none(wired, monkeypatch) -> None:
    wired(RouteSource(flaky=[]))
    assert (
        await r.qa_route_answer("is 02345_keeper_session flaky?", ask_input(), settings, [], "m")
        is None
    )
    wired(RouteSource(down=True))
    assert (
        await r.qa_route_answer("is 02345_keeper_session flaky?", ask_input(), settings, [], "m")
        is None
    )
    wired(RouteSource(flaky=[{"number": 1, "title": "t", "state": "open", "opened_at": None}]))
    assert (
        await r.qa_route_answer(
            "is 02345_keeper_session flaky?",
            ask_input(code_namespace="code-other"),
            settings,
            [],
            "m",
        )
        is None
    )
    monkeypatch.setattr(settings, "memory_ask_code_namespace", "", raising=False)
    assert (
        await r.qa_route_answer("is 02345_keeper_session flaky?", ask_input(), settings, [], "m")
        is None
    )


@pytest.mark.asyncio
async def test_gh_items_fallback_reaches_the_route_when_no_number_is_named(monkeypatch) -> None:
    from server.memory.app.ask import records

    seen: list[str] = []

    async def _route(question, search_input, settings_, results, model):
        seen.append(question)
        return "routed"

    monkeypatch.setattr(r, "qa_route_answer", _route)
    out = await records._gh_items_fallback_answer(
        "is 02345_keeper_session flaky?", ask_input(), settings, [], "m", None
    )
    assert out == "routed" and seen == ["is 02345_keeper_session flaky?"]
