"""A live operation with a cache time answers from this process's cache only while the
result is younger than the lowest of its cache time, its registration's permission lag,
the request's `max_age_s` and `live_cache_ttl_max_s`, and only to the call, principal set,
registration generation and spec that read it."""

from __future__ import annotations

import asyncio
import time
from typing import Any

import pytest

from server.live.app import broker
from server.live.domain.model import EngineAnswer, Leg, LegContext, Operation, Registration
from server.memory.domain.read_receipts import LIVE_ITEM, LIVE_OP, live_receipt_items
from server.settings import settings
from tests.fixtures.live.audit import audit_rows
from tests.fixtures.live.engine import Answer, Fail, ScriptedEngine
from tests.fixtures.live.registrations import ScriptedReach, leg, operation, reach, registration
from tests.unit.clock_fake import ManualClock

MIB = 1024 * 1024


@pytest.fixture
def engine() -> ScriptedEngine:
    engine = ScriptedEngine()
    engine.script("live:events", Answer(items=2))
    return engine


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """The clock the cache reads a result's age on, which the test moves."""
    manual = ManualClock(t=1000.0)
    monkeypatch.setattr(broker, "_cache_clock", manual.monotonic)
    return manual


async def _call(
    engine: ScriptedEngine,
    reg: Registration,
    op: Operation,
    who: ScriptedReach | None = None,
    **call: Any,
) -> Any:
    [result] = await broker.run(
        [leg(reg, engine, leg_id="live:events", op=op, params={"service": "api"}, **call)],
        time.monotonic() + 2,
        who or reach(org=reg.org),
    )
    return result


async def test_permission_lag_bounds_cache(engine: ScriptedEngine, clock: ManualClock) -> None:
    reg = registration("events", permission_lag_s=30)
    op = operation(cache_ttl_s=60)
    first = await _call(engine, reg, op)
    assert (first.state, first.from_cache, engine.calls["live:events"]) == ("searched", False, 1)
    clock.advance(29)
    cached = await _call(engine, reg, op)
    assert (cached.state, cached.rows, cached.from_cache) == ("searched", 2, True)
    assert cached.stats is not None and cached.stats.upstream_calls == 0
    assert engine.calls["live:events"] == 1
    clock.advance(2)
    fresh = await _call(engine, reg, op)
    assert (fresh.from_cache, engine.calls["live:events"]) == (False, 2)


async def test_a_cached_or_shared_leg_is_audited_as_answered_and_leaves_the_calls_receipt(
    engine: ScriptedEngine, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A leg that joined an identical leg's call, and one answered from the cache, leave
    the receipt rows of the leg whose call read the upstream: they name the call that
    answered, never when it was read. Only the cached leg's audit row reads
    `from_cache: true`."""
    rows = audit_rows(monkeypatch)
    engine.script("first", Answer(delay_s=0.1, items=2))
    reg = registration("events")
    op = operation(cache_ttl_s=60)

    def call(leg_id: str) -> Leg:
        return leg(reg, engine, leg_id=leg_id, op=op, params={"service": "api"})

    first, shared = await broker.run([call("first"), call("shared")], time.monotonic() + 2, reach())
    clock.advance(30)
    [cached] = await broker.run([call("cached")], time.monotonic() + 2, reach())
    results = (first, shared, cached)
    assert engine.calls == {"first": 1}
    assert [r.stats.upstream_calls for r in results if r.stats] == [1, 0, 0]
    assert [(r.id, r.from_cache) for r in results] == [
        ("first", False),
        ("shared", False),
        ("cached", True),
    ]
    subjects = [r["subject"] for r in rows if r["event"] == "live.leg"]
    assert [(s["state"], s["rows"], s["from_cache"]) for s in subjects] == [
        ("searched", 2, False),
        ("searched", 2, False),
        ("searched", 2, True),
    ]
    receipt = live_receipt_items([first])
    assert [(item.kind, item.key) for item in receipt] == [
        (LIVE_OP, "recent"),
        (LIVE_ITEM, "team/events/item-0"),
        (LIVE_ITEM, "team/events/item-1"),
    ]
    assert live_receipt_items([shared]) == receipt
    assert live_receipt_items([cached]) == receipt


async def test_max_age_zero_reads_upstream(engine: ScriptedEngine, clock: ManualClock) -> None:
    reg = registration("events")
    op = operation(cache_ttl_s=60)
    await _call(engine, reg, op)
    clock.advance(5)
    assert (await _call(engine, reg, op, max_age_s=0)).from_cache is False
    assert engine.calls["live:events"] == 2
    # A max_age_s=0 read still stores its fresh result for the next reader, and a
    # request's max_age_s only shortens the bound.
    clock.advance(5)
    assert (await _call(engine, reg, op, max_age_s=10)).from_cache is True
    assert (await _call(engine, reg, op, max_age_s=4)).from_cache is False
    assert (await _call(engine, reg, op, max_age_s=600)).from_cache is True
    assert engine.calls["live:events"] == 3


async def test_cache_key_isolates_principals(engine: ScriptedEngine, clock: ManualClock) -> None:
    """Two subjects with the same roles on the namespace share no entry, nor two orgs with
    a source of one name."""
    op = operation(cache_ttl_s=60)
    reg = registration("events")
    alice, bob = reach(subject="alice@example.com"), reach(subject="bob@example.com")
    assert alice.principal != bob.principal
    await _call(engine, reg, op, alice)
    assert (await _call(engine, reg, op, bob)).from_cache is False
    assert engine.calls["live:events"] == 2
    assert (await _call(engine, reg, op, alice)).from_cache is True
    other = registration("events", org="globex")
    assert other.source_name == reg.source_name and other.source_id == reg.source_id
    result = await _call(engine, other, op, reach(org="globex", subject="alice@example.com"))
    assert result.from_cache is False
    assert engine.calls["live:events"] == 3


async def test_cache_key_holds_fields_and_max_rows(
    engine: ScriptedEngine, clock: ManualClock
) -> None:
    engine.script("live:events", Answer(items=2, bytes=1000))
    reg = registration("events")
    op = operation(cache_ttl_s=60)
    await _call(engine, reg, op, fields=("service", "errors"), max_rows=10)
    # Its weight is 8 times its row JSON bytes.
    assert broker._cache().weight == 8 * 1000
    for other in (
        {"fields": ("service",), "max_rows": 10},
        {"fields": ("service", "errors"), "max_rows": 100},
        {"fields": None, "max_rows": 10},
    ):
        assert (await _call(engine, reg, op, **other)).from_cache is False
    assert engine.calls["live:events"] == 4
    same = await _call(engine, reg, op, fields=("service", "errors"), max_rows=10)
    assert same.from_cache is True


async def test_generation_bump_misses(engine: ScriptedEngine, clock: ManualClock) -> None:
    op = operation(cache_ttl_s=60)
    await _call(engine, registration("events"), op)
    rotated = registration("events", generation=2)
    assert (await _call(engine, rotated, op)).from_cache is False
    respecced = registration("events", generation=2, active_spec="spec-2")
    assert (await _call(engine, respecced, op)).from_cache is False
    assert engine.calls["live:events"] == 3


@pytest.mark.parametrize(("bound_mib", "largest_mib"), [(256, 8), (32, 1)])
async def test_entry_over_a_quarter_of_the_bound_not_stored(
    engine: ScriptedEngine, clock: ManualClock, bound_mib: int, largest_mib: int
) -> None:
    """Four of the largest result kept fit the cache's bound, so storing one never
    empties the cache: 8 MiB of row JSON at the 256 MiB ceiling, 1 MiB at the floor."""
    broker._CACHE.maxweight = bound_mib * MIB
    reg = registration("events")
    op = operation(cache_ttl_s=60)
    engine.script("live:events", Answer(items=1, bytes=largest_mib * MIB + 1))
    await _call(engine, reg, op)
    assert len(broker._cache()) == 0
    engine.script("live:events", Answer(items=1, bytes=largest_mib * MIB))
    await _call(engine, reg, op)
    assert (await _call(engine, reg, op)).from_cache is True
    assert engine.calls["live:events"] == 2


async def test_a_result_slower_than_its_bound_is_not_stored(clock: ManualClock) -> None:
    """A result that lands past its serve bound could never be served, so it takes no
    room; one that lands within it is kept for what is left of the bound."""
    reg = registration("events")
    op = operation(cache_ttl_s=5)
    took = [8.0]

    async def slow(one: Leg, ctx: LegContext) -> EngineAnswer:
        clock.advance(took[0])
        return EngineAnswer(bytes=10)

    def call() -> Leg:
        return leg(reg, slow, leg_id="live:events", op=op, params={"service": "api"})

    [late] = await broker.run([call()], time.monotonic() + 2, reach())
    assert late.state == "searched" and len(broker._cache()) == 0
    took[0] = 3.0
    await broker.run([call()], time.monotonic() + 2, reach())
    assert len(broker._cache()) == 1
    took[0] = 0.0
    [cached] = await broker.run([call()], time.monotonic() + 2, reach())
    assert cached.from_cache is True


async def test_an_older_call_landing_last_keeps_the_newer_result(clock: ManualClock) -> None:
    """A call that lands after one asked later never replaces the later one's result,
    which can answer for longer."""
    engine = ScriptedEngine()
    engine.script("older", Answer(delay_s=0.3, items=1))
    engine.script("newer", Answer(items=2))
    reg = registration("events")
    op = operation(cache_ttl_s=60)

    def call(leg_id: str, max_age_s: float | None = None) -> list[Leg]:
        params = {"service": "api"}
        return [leg(reg, engine, leg_id=leg_id, op=op, params=params, max_age_s=max_age_s)]

    older = asyncio.create_task(broker.run(call("older"), time.monotonic() + 2, reach()))
    await asyncio.sleep(0.05)
    clock.advance(1)
    await broker.run(call("newer", max_age_s=0), time.monotonic() + 2, reach())
    await older
    [cached] = await broker.run(call("later"), time.monotonic() + 2, reach())
    assert (cached.from_cache, cached.rows) == (True, 2)
    assert engine.calls == {"older": 1, "newer": 1}


async def test_lowered_ttl_max_applies_at_once(
    engine: ScriptedEngine, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    reg = registration("events")
    op = operation(cache_ttl_s=60)
    await _call(engine, reg, op)
    clock.advance(20)
    assert (await _call(engine, reg, op)).from_cache is True
    monkeypatch.setattr(settings, "live_cache_ttl_max_s", 10)
    assert (await _call(engine, reg, op)).from_cache is False
    # Off: nothing is stored or served.
    monkeypatch.setattr(settings, "live_cache_ttl_max_s", 0)
    broker._cache().clear()
    await _call(engine, reg, op)
    assert len(broker._cache()) == 0


async def test_max_entries_evicts_least_recently_used(
    engine: ScriptedEngine, clock: ManualClock, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "live_cache_max_entries", 2)
    reg = registration("events")
    op = operation(cache_ttl_s=60)
    await _call(engine, reg, op, max_rows=1)
    await _call(engine, reg, op, max_rows=2)
    assert (await _call(engine, reg, op, max_rows=1)).from_cache is True
    await _call(engine, reg, op, max_rows=3)
    assert len(broker._cache()) == 2
    assert (await _call(engine, reg, op, max_rows=1)).from_cache is True
    assert (await _call(engine, reg, op, max_rows=2)).from_cache is False
    assert engine.calls["live:events"] == 4


async def test_only_an_answer_to_a_caller_of_a_cached_operation_is_kept(
    engine: ScriptedEngine, clock: ManualClock
) -> None:
    """A failure, an operation with no cache time, a search leg and Loom's own legs never
    reach the cache."""
    reg = registration("events")
    engine.script("live:events", Fail(cls="other"))
    await _call(engine, reg, operation(cache_ttl_s=60))
    engine.script("live:events", Answer(items=1))
    await _call(engine, reg, operation())
    await broker.run([leg(reg, engine, leg_id="live:events")], time.monotonic() + 2, reach())
    service = leg(reg, engine, leg_id="live:events", op=operation(cache_ttl_s=60))
    await broker.run_service_legs([service], time.monotonic() + 2)
    await broker.run_service_legs([service], time.monotonic() + 2)
    assert len(broker._cache()) == 0
    assert engine.calls["live:events"] == 5
