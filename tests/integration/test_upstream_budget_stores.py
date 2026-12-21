"""The upstream budget on both of its stores: Postgres rows under the Postgres authority, in a
database of each test's own (LOOM_PG_DSN), and KeeperMap keys under the ClickHouse authority
(LOOM_CH_HOST). Every field of a state reads back as written, a write on a moved token lands
nothing, a reservation holds its share until released, a budget outlives the process that
wrote it, method classes draw apart, a pause refuses every draw and the learned rate climbs back a step a clean window, two
principals share the rate, and processes drawing at three times the rate together draw it
and never pass it (server/core/upstream_budget.py, docs/architecture/upstream-budgets.md).
The KeeperMap cases run in the ClickHouse integration job alone: the Postgres job's run
(LOOM_STORAGE_AUTHORITY=postgres) takes the Postgres ones."""

from __future__ import annotations

import asyncio
import math
import os
import time
from collections.abc import AsyncIterator
from dataclasses import replace
from typing import Any

import pytest

from server.core import ch, gcra, pg, upstream_budget
from server.core.upstream_budget import BudgetKey, Declared, Deny, Grant, Unavailable
from server.settings import settings
from tests.integration._pg_database import own_database
from tests.integration._resources import unique_org
from tests.integration.broker_fleet import FleetPlan, in_process, mode_env, run_fleet
from tests.integration.upstream_fake import UpstreamFake, UpstreamPlan

pytestmark = pytest.mark.asyncio


@pytest.fixture(params=["postgres", "clickhouse"])
async def store_env(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch
) -> AsyncIterator[dict[str, str]]:
    """This process on the mode's store, and the environment a child process takes."""
    if request.param == "postgres":
        async with own_database(journal=False, threads_copied=False) as dsn:
            await pg.close_pool()
            monkeypatch.setattr(settings, "storage_authority", "postgres")
            monkeypatch.setattr(settings, "pg_dsn", dsn)
            monkeypatch.setattr(pg, "_expected", None)
            try:
                yield mode_env("postgres", dsn)
            finally:
                await pg.close_pool()
        return
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    if os.environ.get("LOOM_STORAGE_AUTHORITY") == "postgres":
        pytest.skip("the ClickHouse integration job runs the KeeperMap store's cases")
    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    client = ch.get_client()
    await client.connect()
    try:
        yield mode_env("clickhouse")
    finally:
        await client.disconnect()


def _key(method_class: str = "search") -> BudgetKey:
    return BudgetKey(unique_org("budget"), "cred-1", "docs", method_class)


async def _state(key: BudgetKey) -> upstream_budget.BudgetState:
    named = [(key.credential_id, key.upstream, key.method_class)]
    [state] = (await upstream_budget.states_for(key.org, named))[(key.credential_id, key.upstream)]
    assert state.key == key
    return state


async def test_budget_survives_restart(store_env: dict[str, str]) -> None:
    key = _key()
    parts = (key.org, key.credential_id, key.upstream, key.method_class)
    with UpstreamFake() as upstream:
        upstream.configure(UpstreamPlan(rps=10.0, headers="ietf"))
        upstream.throttle_next(120)
        written = await asyncio.to_thread(
            in_process, store_env, "call_and_report", parts, upstream.url, (10.0, None)
        )
    read = await asyncio.to_thread(in_process, store_env, "state", parts)
    assert written["learned_rps"] == 5.0 and written["throttled_24h"] == 1
    assert written["paused_until"] - time.time() == pytest.approx(120, abs=10)
    assert read["learned_rps"] == written["learned_rps"]
    assert read["paused_until"] == pytest.approx(written["paused_until"], abs=0.001)
    assert read["rate_rps"] == 5.0 and read["throttled_24h"] == 1


async def test_every_field_round_trips(store_env: dict[str, str]) -> None:
    key, store = _key(), upstream_budget._store()
    _, now = await store.read(key)
    t = float(int(now))  # whole seconds plus binary fractions: exact as timestamptz and JSON
    a, b = upstream_budget.share_key("live:a"), upstream_budget.share_key("sync")
    hour = int(t // 3600)
    full = gcra.State(
        fencing_token=0,
        tat=t + 0.5,
        declared_rps=10.0,
        header_rps=8.0,
        learned_rps=4.0,
        clean_since=t - 30.25,
        last_decrease=t - 5.5,
        paused_until=t + 120.125,
        shares={a: gcra.Share(1.0, "live", t - 1.5, t + 0.25), b: gcra.Share(2.5, "sync", t, t)},
        holds={"turn-1": gcra.Hold(b, 3.5, t + 5.0)},
        throttled=((hour - 1, 2), (hour, 7)),
    )
    assert await store.write(key, gcra.EMPTY, full, durable=True)
    assert not await store.write(key, gcra.EMPTY, full, durable=True)  # the key exists
    read, _ = await store.read(key)
    assert read == replace(full, fencing_token=1)
    # An update on the token read, as a refusal's seen mark writes it: every field changed.
    update = replace(
        read,
        tat=t + 1.0,
        declared_rps=None,
        header_rps=6.0,
        learned_rps=None,
        clean_since=t - 2.0,
        last_decrease=t - 1.25,
        paused_until=-math.inf,
        shares={b: gcra.Share(1.0, "sync", t + 0.5, t + 0.75)},
        holds={},
        throttled=((hour, 8),),
    )
    assert await store.write(key, read, update, durable=False)
    assert not await store.write(key, read, update, durable=True)  # its token moved on
    assert (await store.read(key))[0] == replace(update, fencing_token=2)


async def test_reserve_then_release(
    store_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "upstream_budget_lease_seconds", 60)  # no hold ends mid-test
    key, limit, store = _key(), Declared(10.0), upstream_budget._store()
    sync = await upstream_budget.reserve(
        key, "sync", principal="sync", holder="turn-1", want_rps=4.0, declared=limit
    )
    live = await upstream_budget.reserve(
        key, "live", principal="live:a", holder="turn-2", want_rps=10.0, declared=limit
    )
    assert (sync.rps, live.rps) == (4.0, 5.0)  # the second principal is held to its half
    assert (await _state(key)).principals == 2
    state, _ = await store.read(key)
    held = {k: (h.principal, h.rps) for k, h in state.holds.items()}
    assert held == {
        "turn-1": (upstream_budget.share_key("sync"), 4.0),
        "turn-2": (upstream_budget.share_key("live:a"), 5.0),
    }
    assert state.holds["turn-1"].until == pytest.approx(sync.until.timestamp(), abs=1e-5)
    await upstream_budget.release(key, holder="turn-1")
    state, _ = await store.read(key)
    assert set(state.holds) == {"turn-2"} and state.fencing_token == 3


async def test_method_classes_separate(store_env: dict[str, str]) -> None:
    # One call every ten seconds and a burst of one: the second draw is refused however
    # long a store round trip takes.
    bulk = _key("bulk")
    search = replace(bulk, method_class="search")
    limit = Declared(0.1)
    answers = [
        await upstream_budget.acquire(bulk, 1, "live", principal="live:a", declared=limit)
        for _ in range(2)
    ]
    assert [type(a) for a in answers] == [Grant, Deny]
    assert isinstance(answers[1], Deny) and answers[1].reason == "rate_limited"
    got = await upstream_budget.acquire(search, 1, "live", principal="live:a", declared=limit)
    assert isinstance(got, Grant)
    by_class = {s.key.method_class: s for s in (await _state(bulk), await _state(search))}
    assert by_class["bulk"].declared_rps == 0.1 and by_class["search"].declared_rps == 0.1


async def test_pause_then_additive_recovery(
    store_env: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gcra, "AIMD_WINDOW_S", 2.0)
    key, limit = _key(), Declared(10.0)
    store = upstream_budget._store()
    state, now = await store.read(key)
    assert await store.write(key, state, replace(state, learned_rps=8.0), durable=True)
    obs = gcra.parse_headers(429, {"Retry-After": "3"}, now=time.time())
    await upstream_budget.report(key, obs, declared=limit)
    paused = await _state(key)
    assert paused.learned_rps == 4.0 and paused.paused_until is not None
    until = paused.paused_until.timestamp()

    async def draw() -> Grant | Deny | None:
        try:
            return await upstream_budget.acquire(key, 1, "live", principal="live:a", declared=limit)
        except Unavailable:  # a store slower than its wait: this draw is refused
            return None

    refused: list[Deny] = []
    while time.time() < until - 0.2:
        got = await draw()
        assert not isinstance(got, Grant), "a draw was granted during the pause"
        if got is not None:
            refused.append(got)
        await asyncio.sleep(0.1)
    assert refused and {d.reason for d in refused} == {"paused"}
    await asyncio.sleep(max(0.0, until - time.time()) + 0.1)
    assert (await _state(key)).learned_rps == 4.0

    steps: list[tuple[float, float]] = []  # (store time, learned rate) at each change
    deadline = time.time() + 30.0
    while time.time() < deadline and len(steps) < 3:
        got = await draw()
        learned = (await _state(key)).learned_rps
        if isinstance(got, Grant) and (not steps or steps[-1][1] != learned):
            steps.append((got.at.timestamp(), learned or 10.0))
        await asyncio.sleep(0.25)
    assert [r for _, r in steps] == [5.0, 6.0, 7.0], steps
    gaps = [b - a for (a, _), (b, _) in zip(steps, steps[1:], strict=False)]
    assert all(g >= gcra.AIMD_WINDOW_S - 0.01 for g in gaps), steps


@pytest.mark.slow
async def test_two_classes_fair_share(store_env: dict[str, str]) -> None:
    rate = 10.0
    key, limit = _key(), Declared(rate)
    grants: dict[str, list[float]] = {"live:a": [], "sync": []}
    end = time.time() + 120.0

    async def offer(principal: str, cls: Any) -> None:
        # At most 30 draws a second: a draw that took longer is followed by the next at once.
        due = time.monotonic()
        while time.time() < end:
            try:
                got = await upstream_budget.acquire(
                    key, 1, cls, principal=principal, declared=limit
                )
            except Unavailable:  # a store slower than its wait: this draw is refused
                got = None
            if isinstance(got, Grant):
                grants[principal].append(got.at.timestamp())
            now = time.monotonic()
            due = max(due + 1 / 30, now)
            await asyncio.sleep(due - now)

    await asyncio.gather(offer("live:a", "live"), offer("sync", "sync"))
    start = min(min(ts) for ts in grants.values())
    for window in range(2):
        lo, hi = start + 60 * window, start + 60 * (window + 1)
        counts = {p: sum(lo <= t < hi for t in ts) for p, ts in grants.items()}
        assert min(counts.values()) >= 0.95 * rate / 2 * 60, counts


@pytest.mark.slow
async def test_gcra_replay_holds(store_env: dict[str, str]) -> None:
    key, mode = _key(), store_env["LOOM_STORAGE_AUTHORITY"]
    parts = (key.org, key.credential_id, key.upstream, key.method_class)
    plan = FleetPlan(
        mode, parts, Declared(10.0), replicas=4, bots=4, bot_rps=8.0, native_sync=False, seconds=60
    )
    with UpstreamFake() as upstream:
        result = await asyncio.to_thread(run_fleet, plan, upstream, store_env)
    rate, burst = 10.0, 10
    for window_s in (1.0, 10.0, 60.0):
        assert result.most_in(window_s) <= rate * window_s + burst, (window_s, result.windows())
    # The fleet draws the budget, not just under it: nearly the whole rate over the minute,
    # with the store answering all but a rare draw.
    assert len(result.grants) >= 0.9 * rate * plan.seconds, result.windows(10.0)
    assert result.unavailable <= len(result.grants) // 100, result.unavailable
    assert len(result.arrivals) == len(result.grants)
