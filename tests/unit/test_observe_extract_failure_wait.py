"""A ready session whose distillation failed, or that loaded nothing, waits before the
scan takes it again, twice as long after each failure; a held call waits its hold, not
a failure's. Run on clickhouse-local, so the wait is checked where it applies: in the
statement, before the ranking."""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import BackendTimeoutError, ModelCallRefused, OverloadedError
from server.core.pg import PostgresUnavailableError
from server.llm import customer
from server.memory.store.pg_memory import AdmissionContendedError
from server.memory.workers import observe_extract
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.clock_fake import ManualClock

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

BASE = 1000


def _observations(session: str, n: int, first: str, last: str) -> str:
    return (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_id, "
        "memory_key, memory_type, tags, created_at) SELECT 'o', 'ns', 'a', '-', "
        f"'{session}', generateUUIDv4(), concat('obs:{session}:', toString(number)), "
        f"'episodic', ['observation', 'crystallize:ready'], if(number = 0, {first}, {last}) "
        f"FROM numbers({n})"
    )


async def _no_switched_off_orgs() -> set[str]:
    return set()


class _World:
    """Two ready sessions, `bad` (older) and `ok`, one slot per pass, a manual clock, and a
    distillation that does whatever `outcome` holds: raise it, or return."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, load: bool = True) -> None:
        self.clock = ManualClock(t=1000.0)
        self.outcome: BaseException | None = RuntimeError("the model refused")
        self.ch = LocalCH(
            ddl("memory"),
            _observations("bad", 3, "now() - INTERVAL 2 DAY", "now() - INTERVAL 2 DAY"),
            _observations("ok", 5, "now() - INTERVAL 1 DAY", "now() - INTERVAL 1 DAY"),
        )
        self.cfg = observe_extract.ObserveExtractConfig(max_sessions_per_pass=1)

        async def observations(session: Any, cfg: Any, ch: Any) -> list[Any]:
            obs = SimpleNamespace(
                memory_key="obs:1", actor="", version=1, sensitivity="", value="v"
            )
            return [obs] if load else []

        async def distill(session: Any, observations: Any) -> Any:
            if self.outcome is not None:
                raise self.outcome
            return SimpleNamespace(written=0, observations=0, events=0, extra_failures=[])

        monkeypatch.setattr(customer, "switched_off_orgs", _no_switched_off_orgs)
        monkeypatch.setattr(observe_extract, "time", self.clock)
        monkeypatch.setattr(observe_extract, "_backoff", {})
        monkeypatch.setattr(settings, "observe_extract_backoff_base_seconds", BASE)
        monkeypatch.setattr(settings, "observe_extract_backoff_cap_seconds", 3 * BASE)
        monkeypatch.setattr("server.core.ch.get_client", lambda: self.ch)
        monkeypatch.setattr(observe_extract, "_load_session_observations", observations)
        monkeypatch.setattr(observe_extract, "_distill_session", distill)

    async def taken(self) -> str:
        got = await observe_extract.find_ready_sessions(self.cfg, ch=self.ch, refused=[])
        return got[0]["session_id"]

    async def a_pass(self) -> None:
        await observe_extract.run_pass(self.cfg)

    async def back_after(self, seconds: float) -> None:
        """`bad` is passed over until `seconds` from now, and taken again then."""
        self.clock.advance(seconds - 1)
        assert await self.taken() == "ok"
        self.clock.advance(1)
        assert await self.taken() == "bad"


@pytest.mark.asyncio
async def test_a_failed_session_waits_twice_as_long_each_time_up_to_the_cap(monkeypatch) -> None:
    world = _World(monkeypatch)
    assert await world.taken() == "bad"
    for wait in (BASE, 2 * BASE, 3 * BASE, 3 * BASE):  # the cap is three times the base
        await world.a_pass()
        await world.back_after(wait)


@pytest.mark.asyncio
async def test_a_distilled_session_starts_from_the_first_wait_again(monkeypatch) -> None:
    world = _World(monkeypatch)
    await world.a_pass()
    await world.back_after(BASE)
    await world.a_pass()
    await world.back_after(2 * BASE)
    world.outcome = None
    await world.a_pass()
    world.outcome = RuntimeError("the model refused")
    await world.a_pass()
    await world.back_after(BASE)


@pytest.mark.asyncio
async def test_a_session_that_loads_nothing_waits_too(monkeypatch) -> None:
    """Listed by ClickHouse, but every head is done already (a done mark not delivered)."""
    world = _World(monkeypatch, load=False)
    await world.a_pass()
    await world.back_after(BASE)


@pytest.mark.asyncio
async def test_a_held_call_waits_its_hold_and_keeps_the_failure_wait(monkeypatch) -> None:
    world = _World(monkeypatch)
    await world.a_pass()  # a failure: the next one waits twice the base
    await world.back_after(BASE)
    world.outcome = ModelCallRefused("budget", hold_s=60)
    await world.a_pass()
    await world.back_after(60)
    world.outcome = RuntimeError("the model refused")
    await world.a_pass()
    await world.back_after(2 * BASE)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        OverloadedError("pool busy"),
        BackendTimeoutError("statement ran past its deadline"),
        PostgresUnavailableError("the connection closed"),
        AdmissionContendedError("marks contended"),
        customer.SwitchUnread("switch too old"),
    ],
)
async def test_a_store_or_switch_fault_is_not_the_sessions(monkeypatch, error) -> None:
    """Busy stores and stale copies hold every session alike: the next scan takes the
    session again, and its next failure waits as if the fault never happened."""
    world = _World(monkeypatch)
    await world.a_pass()
    await world.back_after(BASE)
    world.outcome = error
    await world.a_pass()
    assert await world.taken() == "bad"
    world.outcome = RuntimeError("the model refused")
    await world.a_pass()
    await world.back_after(2 * BASE)


@pytest.mark.asyncio
async def test_a_call_with_no_customer_waits_as_a_failure(monkeypatch) -> None:
    """Never retried by the call path, so a pass would take it again for nothing."""
    world = _World(monkeypatch)
    world.outcome = customer.Unattributed("names no customer")
    await world.a_pass()
    await world.back_after(BASE)


@pytest.mark.asyncio
async def test_a_wait_a_cap_past_its_end_is_forgotten(monkeypatch) -> None:
    world = _World(monkeypatch)
    await world.a_pass()
    await world.back_after(BASE)
    await world.a_pass()  # the next failure would wait twice the base
    world.clock.advance(2 * BASE + 3 * BASE + 1)
    assert await world.taken() == "bad"
    assert observe_extract._backoff == {}
    await world.a_pass()
    await world.back_after(BASE)


@pytest.mark.asyncio
async def test_the_first_wait_is_capped_too(monkeypatch) -> None:
    world = _World(monkeypatch)
    monkeypatch.setattr(settings, "observe_extract_backoff_base_seconds", 5 * BASE)
    await world.a_pass()
    await world.back_after(3 * BASE)


@pytest.mark.asyncio
async def test_a_waiting_session_takes_no_rank_from_the_sessions_behind_it(monkeypatch) -> None:
    """Left out before the ranking, its age slot goes to the next oldest session, not to
    the size list."""
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(customer, "switched_off_orgs", _no_switched_off_orgs)
    monkeypatch.setattr(observe_extract, "time", clock)
    monkeypatch.setattr(observe_extract, "_backoff", {})
    ch = LocalCH(
        ddl("memory"),
        _observations("waiting", 4, "now() - INTERVAL 4 DAY", "now() - INTERVAL 4 DAY"),
        _observations("busy", 50, "now() - INTERVAL 3 DAY", "now()"),
        _observations("s1", 2, "now() - INTERVAL 1 DAY", "now() - INTERVAL 1 DAY"),
        _observations("s2", 3, "now() - INTERVAL 1 DAY", "now() - INTERVAL 1 DAY"),
    )
    observe_extract._note_failure(
        {"org": "o", "namespace": "ns", "agent": "a", "user_id": "-", "session_id": "waiting"}
    )
    cfg = observe_extract.ObserveExtractConfig(max_sessions_per_pass=2)
    got = await observe_extract.find_ready_sessions(cfg, ch=ch, refused=[])
    assert [s["session_id"] for s in got] == ["s1", "busy"]


@pytest.mark.asyncio
async def test_a_waiting_session_is_left_out_of_the_buffer_scan_too(monkeypatch) -> None:
    monkeypatch.setattr(customer, "switched_off_orgs", _no_switched_off_orgs)
    monkeypatch.setattr(observe_extract, "time", ManualClock(t=1000.0))
    monkeypatch.setattr(observe_extract, "_backoff", {})
    monkeypatch.setattr(settings, "observe_extract_backoff_base_seconds", BASE)
    ch = LocalCH(
        ddl("memory"),
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_id, "
        "memory_key, memory_type, tags, value) SELECT 'o', 'ns', 'a', '-', 'full', "
        "generateUUIDv4(), concat('obs:full:', toString(number)), 'episodic', "
        "['observation'], repeat('x', 100) FROM numbers(3)",
    )
    cfg = observe_extract.ObserveExtractConfig(
        max_sessions_per_pass=2, buffer_chars=50, buffer_min_observations=1
    )
    got = await observe_extract.find_ready_sessions(cfg, ch=ch, refused=[])
    assert [(s["session_id"], s["trigger"]) for s in got] == [("full", "buffer")]
    observe_extract._note_failure(
        {"org": "o", "namespace": "ns", "agent": "a", "user_id": "-", "session_id": "full"}
    )
    assert await observe_extract.find_ready_sessions(cfg, ch=ch, refused=[]) == []
