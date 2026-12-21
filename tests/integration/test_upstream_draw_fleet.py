"""Processes whose calls take the clients' draw path share one upstream budget, as a
deployment's replicas do: each call draws first and reports its answer, a refusal is
waited out inside the draw, together the processes draw the declared rate and never pass
it, a `Retry-After` answered to one of them stops every one, and a store that is down
lets no call out, on each store (server/clients/upstream_draw.py,
docs/architecture/upstream-budgets.md). The KeeperMap case runs in the ClickHouse
integration job alone, as `test_upstream_budget_stores.py`'s do."""

from __future__ import annotations

import asyncio

import pytest

from server.core.upstream_budget import Declared
from tests.integration._eventually import eventually
from tests.integration._ports import free_port
from tests.integration._resources import unique_org
from tests.integration.broker_fleet import FleetPlan, run_fleet
from tests.integration.test_upstream_budget_stores import store_env as store_env  # the fixture
from tests.integration.upstream_fake import UpstreamFake

pytestmark = pytest.mark.asyncio


def _plan(store_env: dict[str, str], seconds: float, *, store_up: bool = True) -> FleetPlan:
    """Three processes drawing through the clients' path at a declared 10 a second."""
    return FleetPlan(
        store_env["LOOM_STORAGE_AUTHORITY"],  # type: ignore[arg-type]
        (unique_org("draws"), "source:fleet", "docs", "default"),
        Declared(10.0),
        replicas=3,
        bots=3,
        bot_rps=8.0,
        seconds=seconds,
        via="draw",
        store_up=store_up,
    )


@pytest.mark.slow
async def test_drawing_processes_share_the_declared_rate(store_env: dict[str, str]) -> None:
    rate, burst = 10.0, 10
    plan = _plan(store_env, 30)
    with UpstreamFake() as upstream:
        result = await asyncio.to_thread(run_fleet, plan, upstream, store_env)
    for window_s in (1.0, 10.0, 30.0):
        assert result.most_in(window_s) <= rate * window_s + burst, (window_s, result.windows(1))
    # Every call drew first, and the fleet uses nearly the whole rate.
    assert len(result.arrivals) == len(result.grants)
    assert len(result.grants) >= 0.85 * rate * plan.seconds, result.windows(5.0)
    assert result.unavailable <= len(result.grants) // 100, result.unavailable
    # The sync loops drew beside the live ones.
    assert {a.principal for a in result.arrivals} >= {"sync", "live:bot0"}


@pytest.mark.slow
async def test_retry_after_stops_every_process(store_env: dict[str, str]) -> None:
    pause = 30
    with UpstreamFake() as upstream:
        fleet = asyncio.create_task(
            asyncio.to_thread(run_fleet, _plan(store_env, 45), upstream, store_env)
        )
        # The processes start together once each has imported the server: wait for their
        # first calls, then let them draw at the rate.
        await eventually(lambda: asyncio.to_thread(upstream.arrivals), max_wait=180)
        await asyncio.sleep(2)
        await asyncio.to_thread(upstream.throttle_next, pause)
        result = await fleet
    [throttled] = [a for a in result.arrivals if a.status == 429]
    # The process that met the 429 paused the budget: no process sent a call until the
    # pause ended, but for a call already granted as the report landed.
    paused = [a for a in result.arrivals if throttled.t + 0.1 < a.t < throttled.t + pause]
    assert paused == [], paused
    assert any(a.t >= throttled.t + pause for a in result.arrivals)
    assert len({a.principal for a in result.arrivals if a.t > throttled.t + pause}) > 1


@pytest.mark.slow
async def test_budget_store_down_no_call_fleet(store_env: dict[str, str]) -> None:
    closed = free_port()  # nothing listens on it
    if store_env["LOOM_STORAGE_AUTHORITY"] == "postgres":
        down = store_env | {"LOOM_PG_DSN": f"postgresql://loom@127.0.0.1:{closed}/loom"}
    else:
        down = store_env | {"LOOM_CH_HOST": "127.0.0.1", "LOOM_CH_PORT": str(closed)}
    plan = _plan(store_env, 5, store_up=False)
    with UpstreamFake() as upstream:
        result = await asyncio.to_thread(run_fleet, plan, upstream, down)
    # Every draw raised Unavailable: no grant, and no call reached the upstream.
    assert result.arrivals == [] and result.grants == []
    assert result.unavailable >= plan.replicas * plan.seconds
