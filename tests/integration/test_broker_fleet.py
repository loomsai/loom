"""Replicas drawing call by call and source workers pacing to renewed reservations share one
upstream budget, on each store: together they never pass the declared rate in any minute,
the upstream answers none of them 429, and while every principal has demand each live
principal gets its fair share and the sync turns, native and remote together, get theirs
(docs/architecture/upstream-budgets.md#remote-holders). The KeeperMap case runs in the
ClickHouse integration job alone, as `test_upstream_budget_stores.py`'s do."""

from __future__ import annotations

import asyncio

import pytest

from server.core.upstream_budget import Declared
from tests.integration._resources import unique_org
from tests.integration.broker_fleet import FleetPlan, run_fleet
from tests.integration.test_upstream_budget_stores import store_env as store_env  # the fixture
from tests.integration.upstream_fake import Arrival, UpstreamFake, UpstreamPlan, per_window

pytestmark = pytest.mark.asyncio

RATE = 10.0
BURST = 30.0  # the upstream's bucket: what the budget's own burst and pacing jitter may use
WINDOW_S = 60.0
BOTS = 5
# Five live principals and `sync`: each one's share of a minute while all have demand.
FAIR = RATE / (BOTS + 1) * WINDOW_S


def _shares(arrivals: list[Arrival], start: float) -> list[dict[str, int]]:
    """Each minute's calls by principal, the worker turns' together under `workers`: they
    and the replicas' native turns draw as the one principal `sync`."""
    minutes: list[dict[str, int]] = []
    for a in arrivals:
        i = int((a.t - start) // WINDOW_S)
        minutes.extend({} for _ in range(i + 1 - len(minutes)))
        who = "workers" if a.principal.startswith("sync:turn-") else a.principal
        minutes[i][who] = minutes[i].get(who, 0) + 1
    return minutes


@pytest.mark.slow
async def test_fleet_holds_limit_and_fair_shares(store_env: dict[str, str]) -> None:
    plan = FleetPlan(
        store_env["LOOM_STORAGE_AUTHORITY"],  # type: ignore[arg-type]
        (unique_org("fleet"), "connection:fleet", "docs", "default"),
        Declared(RATE),
        replicas=4,
        bots=BOTS,
        bot_rps=100.0,
        workers=3,
        seconds=10 * WINDOW_S,
        via="draw",
    )
    with UpstreamFake() as upstream:
        upstream.configure(UpstreamPlan(rps=RATE, burst=BURST))
        result = await asyncio.to_thread(run_fleet, plan, upstream, store_env)
    arrivals = sorted(result.arrivals, key=lambda a: a.t)
    windows = per_window(arrivals, WINDOW_S)
    minutes = _shares(arrivals, arrivals[0].t)
    print(f"\n{plan.mode}: calls a minute {windows}, worst {max(windows)}")
    for i, minute in enumerate(minutes):
        print(f"  minute {i + 1}: {dict(sorted(minute.items()))}")

    assert max(windows) <= RATE * WINDOW_S + BURST, windows
    assert [a for a in arrivals if a.status == 429] == []
    # The workers' calls went out beside the replicas' sync turns.
    assert sum(minute.get("workers", 0) for minute in minutes) > 0, minutes
    # Minutes 2 to 10, every principal with demand: the first fills the shares, and the
    # last ends as the processes stop.
    for i, minute in enumerate(minutes[1:10], start=2):
        for bot in range(BOTS):
            got = minute.get(f"live:bot{bot}", 0)
            assert 0.8 * FAIR <= got <= 1.2 * FAIR, (i, bot, minute)
        assert minute.get("sync", 0) + minute.get("workers", 0) >= 0.8 * FAIR, (i, minute)
