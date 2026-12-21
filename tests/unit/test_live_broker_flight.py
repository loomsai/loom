"""Identical live legs that miss the cache share one upstream call in a process, asked
within each one's serve bound: a leg that joins it never cancels it, counts its wait as a
wait on the upstream, and runs it once more, as a second call the later legs share, only
when the first leg's own time, not the registration's bound, ended it."""

from __future__ import annotations

import asyncio
import time

import pytest

from server.core import request_work
from server.live.app import broker
from server.live.domain.model import Leg, LegResult
from server.settings import settings
from tests.fixtures.live.engine import Answer, Hang, ScriptedEngine
from tests.fixtures.live.registrations import leg, operation, reach, registration
from tests.unit.clock_fake import ManualClock

REG = registration("events")
OP = operation(cache_ttl_s=60)


@pytest.fixture
def engine() -> ScriptedEngine:
    return ScriptedEngine()


def _leg(engine: ScriptedEngine, leg_id: str) -> Leg:
    return leg(REG, engine, leg_id=leg_id, op=OP, params={"service": "api"})


async def test_identical_concurrent_legs_one_call(engine: ScriptedEngine) -> None:
    ids = [f"call-{n}" for n in range(5)]
    for leg_id in ids:
        engine.script(leg_id, Answer(delay_s=0.2, items=3))
    results = await broker.run([_leg(engine, i) for i in ids], time.monotonic() + 3, reach())
    assert sum(engine.calls.values()) == 1
    assert [(r.id, r.state, r.rows) for r in results] == [(i, "searched", 3) for i in ids]
    # The four legs that joined the call sent nothing of their own, and none of them was
    # served from the cache.
    assert sorted(r.stats.upstream_calls for r in results if r.stats) == [0, 0, 0, 0, 1]
    assert not any(r.from_cache for r in results)


async def test_follower_with_more_time_runs_own_call(engine: ScriptedEngine) -> None:
    engine.script("short", Hang())
    engine.script("long", Answer(items=1))
    began = time.monotonic()
    leader = asyncio.create_task(broker.run([_leg(engine, "short")], began + 0.6, reach()))
    await asyncio.sleep(0.05)
    [follower] = await broker.run([_leg(engine, "long")], began + 3, reach())
    [cut] = await leader
    assert (cut.state, cut.reason) == ("cut_off", "deadline")
    assert (follower.state, follower.rows) == ("searched", 1)
    assert engine.calls == {"short": 1, "long": 1}


async def test_later_legs_share_one_second_call(engine: ScriptedEngine) -> None:
    engine.script("short", Hang())
    for leg_id in ("long-1", "long-2", "long-3"):
        engine.script(leg_id, Answer(delay_s=0.1, items=1))
    began = time.monotonic()
    leader = asyncio.create_task(broker.run([_leg(engine, "short")], began + 0.6, reach()))
    await asyncio.sleep(0.05)
    later = [_leg(engine, f"long-{n}") for n in (1, 2, 3)]
    results = await broker.run(later, began + 3, reach())
    [cut] = await leader
    assert (cut.state, cut.reason) == ("cut_off", "deadline")
    assert [(r.state, r.rows) for r in results] == [("searched", 1)] * 3
    assert engine.calls["short"] == 1
    assert sum(engine.calls.values()) == 2


async def test_no_second_call_when_the_registration_bound_ended_it(
    engine: ScriptedEngine,
) -> None:
    """A later leg with more time left would be cut at the same `max_execution_s`."""
    reg = registration("events", max_execution_s=0.3)
    engine.script("first", Hang())
    began = time.monotonic()
    first = leg(reg, engine, leg_id="first", op=OP, params={"service": "api"})
    leader = asyncio.create_task(broker.run([first], began + 3, reach()))
    await asyncio.sleep(0.05)
    later = leg(reg, engine, leg_id="later", op=OP, params={"service": "api"})
    [joined] = await broker.run([later], began + 3, reach())
    [cut] = await leader
    assert (cut.state, cut.reason) == ("cut_off", "deadline")
    assert (joined.state, joined.reason) == ("cut_off", "deadline")
    assert time.monotonic() - began < 1
    assert engine.calls == {"first": 1}


async def test_leaving_waiter_does_not_cancel_leader(
    engine: ScriptedEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    counted: list[dict[str, str]] = []
    monkeypatch.setattr(broker.metrics, "record_live_cache", lambda **kw: counted.append(kw))
    engine.script("leader", Answer(delay_s=0.6, items=2))
    began = time.monotonic()
    leader = asyncio.create_task(broker.run([_leg(engine, "leader")], began + 3, reach()))
    await asyncio.sleep(0.05)
    [left] = await broker.run([_leg(engine, "waiter")], began + 0.3, reach())
    assert (left.state, left.reason) == ("cut_off", "deadline")
    assert time.monotonic() - began < 0.5
    [answered] = await leader
    assert (answered.state, answered.rows) == ("searched", 2)
    assert "leader" not in engine.cancelled
    assert engine.calls == {"leader": 1}
    assert [c["outcome"] for c in counted] == ["miss", "left", "stored"]


async def test_a_cancelled_first_leg_leaves_the_call_to_the_others(
    engine: ScriptedEngine,
) -> None:
    engine.script("first", Answer(delay_s=0.3, items=2))
    began = time.monotonic()
    first = asyncio.create_task(broker.run([_leg(engine, "first")], began + 3, reach()))
    await asyncio.sleep(0.05)
    joined = asyncio.create_task(broker.run([_leg(engine, "joined")], began + 3, reach()))
    await asyncio.sleep(0.05)
    first.cancel()
    [answered] = await joined
    with pytest.raises(asyncio.CancelledError):
        await first
    assert (answered.state, answered.rows) == ("searched", 2)
    assert engine.calls == {"first": 1} and not engine.cancelled
    assert len(broker._cache()) == 1


async def test_a_joining_request_counts_its_wait_as_an_upstream_wait(
    engine: ScriptedEngine,
) -> None:
    """The call runs in the first leg's context; the request of a leg that joins it counts
    its own wait, so its latency budget leaves the upstream's time out too."""
    engine.script("first", Answer(delay_s=0.5, items=1))

    async def request(leg_id: str, after_s: float) -> int:
        request_work.begin()
        await asyncio.sleep(after_s)
        await broker.run([_leg(engine, leg_id)], time.monotonic() + 3, reach())
        return request_work.provider_wait_ms()

    first, joined = await asyncio.gather(request("first", 0), request("joined", 0.05))
    assert engine.calls == {"first": 1}
    assert first >= 450 and joined >= 300


async def test_a_leg_joins_only_a_call_asked_within_its_bound(
    engine: ScriptedEngine, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A shared answer is never older than a cached one could be: a leg the running call
    is too old for makes its own call, which the legs after it join instead, and a leg
    that asks `max_age_s` 0 joins none."""
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(broker, "_cache_clock", clock.monotonic)
    reg = registration("events", permission_lag_s=30)

    def run(leg_id: str, max_age_s: float | None = None) -> asyncio.Task[list[LegResult]]:
        one = leg(reg, engine, leg_id=leg_id, op=OP, params={"service": "api"}, max_age_s=max_age_s)
        return asyncio.create_task(broker.run([one], began + 3, reach()))

    engine.script("first", Answer(delay_s=0.4, items=1))
    engine.script("fresh", Answer(delay_s=0.3, items=2))
    engine.script("unasked", Answer(items=3))
    began = time.monotonic()
    first = run("first")
    await asyncio.sleep(0.05)
    clock.advance(30)
    fresh = run("fresh")
    await asyncio.sleep(0.05)
    joined = run("joined")
    await asyncio.sleep(0.05)
    unasked = run("unasked", max_age_s=0)
    results = [r for [r] in await asyncio.gather(first, fresh, joined, unasked)]
    assert engine.calls == {"first": 1, "fresh": 1, "unasked": 1}
    assert [(r.id, r.rows) for r in results] == [
        ("first", 1),
        ("fresh", 2),
        ("joined", 2),
        ("unasked", 3),
    ]
    assert results[2].stats is not None and results[2].stats.upstream_calls == 0


@pytest.mark.parametrize(
    ("permission_lag_s", "ttl_max_s"),
    [(0.0, 300.0), (60.0, 0.0)],
    ids=["permission_lag_s", "live_cache_ttl_max_s"],
)
async def test_a_zero_serve_bound_shares_no_call(
    engine: ScriptedEngine,
    monkeypatch: pytest.MonkeyPatch,
    permission_lag_s: float,
    ttl_max_s: float,
) -> None:
    """A registration's `permission_lag_s` of 0, or a `live_cache_ttl_max_s` of 0, caches
    nothing, and each of two identical legs run at once calls the source itself."""
    monkeypatch.setattr(settings, "live_cache_ttl_max_s", ttl_max_s)
    reg = registration("events", permission_lag_s=permission_lag_s)
    ids = ("first", "second")
    for leg_id in ids:
        engine.script(leg_id, Answer(delay_s=0.2, items=1))
    legs = [leg(reg, engine, leg_id=i, op=OP, params={"service": "api"}) for i in ids]
    results = await broker.run(legs, time.monotonic() + 3, reach())
    assert engine.calls == {"first": 1, "second": 1}
    assert [(r.state, r.from_cache) for r in results] == [("searched", False)] * 2
    assert len(broker._cache()) == 0


async def test_a_later_leg_with_time_runs_its_own_call_after_a_budget_skip(
    engine: ScriptedEngine,
) -> None:
    """The first leg gave up waiting for a slot at its own cut less `live_leg_min_ms`; a
    later leg with more time waits for one itself."""
    reg = registration("events", max_in_flight=1)
    engine.script("holder", Answer(delay_s=0.8))
    engine.script("later", Answer(items=1))
    began = time.monotonic()
    holder = asyncio.create_task(
        broker.run([leg(reg, engine, leg_id="holder")], began + 3, reach())
    )
    await asyncio.sleep(0.02)
    one = leg(reg, engine, leg_id="first", op=OP, params={"service": "api"})
    first = asyncio.create_task(broker.run([one], began + 0.6, reach()))
    await asyncio.sleep(0.05)
    later = leg(reg, engine, leg_id="later", op=OP, params={"service": "api"})
    [answered] = await broker.run([later], began + 3, reach())
    [skipped] = await first
    await holder
    assert (skipped.state, skipped.reason) == ("skipped", "budget")
    assert (answered.state, answered.rows) == ("searched", 1)
    assert engine.calls == {"holder": 1, "later": 1}
