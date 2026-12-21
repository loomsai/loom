"""A sync turn's draws from the upstream budget, end to end over the page store kind and
the unit suite's in-memory budget store: a store that cannot answer sends nothing and
ends the turn `upstream_budget_unavailable`, charging no page for it even when a kind's
own handler meets the error; a `Retry-After` pauses the budget, so the next turn sends
nothing before it; and a turn waits for the budget until the pass's end, past its start
window. Every other kind's store-down case lives beside its fixture, as its quiet turn
does (`test_a_turn_whose_budget_store_is_down_sends_nothing`)."""

from __future__ import annotations

from datetime import datetime

import httpx
import pytest

from server.clients import upstream_draw
from server.core.upstream_budget import BudgetKey
from server.knowledge.app import source_sync
from server.knowledge.store import sources as source_store
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_notion_source_sync import DS, ORG, PAGE, ROW1, _detail, _run, _Store
from tests.unit.test_notion_source_sync import world as world  # the fixture
from tests.unit.upstream_budget_fake import FakeBudgets

KEY = BudgetKey(ORG, "source:id-wiki", "notion", "default")


def test_a_store_that_cannot_answer_sends_nothing_and_ends_the_turn_with_that_reason(
    world: _Store, upstream_budgets: FakeBudgets
) -> None:
    upstream_budgets.down = True
    result = _run()
    assert world.requests == [] and world.upserts == 0
    detail = _detail(world)
    assert (detail["status"], detail["error"]) == ("upstream_budget_unavailable",) * 2
    assert detail["paused_until"] == ""
    # The pass counts it; the failing-sources read does not list it.
    assert result.failed == 1 and detail["status"] in source_store.PASSED_STATUSES
    # The store answers again: the next pass syncs.
    upstream_budgets.down = False
    _run()
    assert _detail(world)["status"] == "ok" and world.upserts == 3


def test_a_store_lost_mid_turn_ends_it_with_that_reason_and_charges_no_page(
    world: _Store, upstream_budgets: FakeBudgets
) -> None:
    # A page the upstream failed to read waits one pass.
    world.answers[f"/blocks/{ROW1}/children"] = httpx.Response(500)
    _run()
    waits = _detail(world)["file_waits"]
    assert waits[ROW1][1:] == [1, "http_500"]
    del world.answers[f"/blocks/{ROW1}/children"]

    # The data source's listing is the turn's last answer before the store goes away; the
    # first page's read then fails inside the kind's own per-page handler.
    def listing(request: httpx.Request) -> httpx.Response:
        upstream_budgets.down = True
        rows = [world.pages[r] for r in world.rows]
        status = {"type": "complete"}
        return httpx.Response(
            200, json={"results": rows, "has_more": False, "request_status": status}
        )

    world.answers[f"/data_sources/{DS}/query"] = listing
    world.requests.clear()
    _run()
    sent = [r.url.path for r in world.requests]
    assert sent[-1].endswith(f"/data_sources/{DS}/query")  # nothing after it
    detail = _detail(world)
    assert detail["status"] == "upstream_budget_unavailable" and detail["paused_until"] == ""
    # The store's failure is no page's: the waiting page's count stands, no other waits.
    assert detail["file_waits"] == waits


def test_a_retry_after_records_when_the_turn_continues_and_the_next_turn_sends_nothing(
    world: _Store, upstream_budgets: FakeBudgets
) -> None:
    world.answers[f"/pages/{PAGE}"] = httpx.Response(429, headers={"Retry-After": "30"})
    _run()
    detail = _detail(world)
    assert detail["status"] == "rate_limited"
    # On the budget store's clock, which names the pause on every surface.
    paused = datetime.fromisoformat(detail["paused_until"]).timestamp()
    assert paused == pytest.approx(upstream_budgets.now + 30, abs=1)
    assert upstream_budgets.paused(KEY) == pytest.approx(30, abs=1)
    # Within the pause, the next turn's first draw is refused past its longest wait.
    world.requests.clear()
    _run()
    assert world.requests == []
    assert _detail(world)["status"] == "rate_limited"


def test_a_refusal_after_the_pass_stops_starting_work_is_waited_out(
    world: _Store,
    upstream_budgets: FakeBudgets,
    budget_waits: list[float],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The pass's start window ends while the turn reads its page: the turn runs on to the
    # pass's end, and the budget's spacing before each later request is waited out, never
    # a rate limit.
    budget = source_sync._budget()
    monkeypatch.setattr(source_sync, "_budget", lambda: budget)
    page = world.pages[PAGE]

    def window_ends(request: httpx.Request) -> httpx.Response:
        monkeypatch.setattr(upstream_draw, "_monotonic", lambda: budget.stop_after + 1)
        return httpx.Response(200, json=page)

    world.answers[f"/pages/{PAGE}"] = window_ends
    _run()
    assert _detail(world)["status"] == "ok" and world.upserts == 3
    # Each request after the first waited one documented spacing, the window's end or not.
    assert budget_waits == pytest.approx([0.35] * (len(world.requests) - 1))
