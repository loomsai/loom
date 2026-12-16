"""The manual clock moves only when told and records every sleep; `idle_time` runs a loop
on it; installed as the process clock, it leaves the org directory of a unit test readable."""

from __future__ import annotations

import asyncio
import time

import pytest

from server.core import org_registry
from tests.unit.clock_fake import ManualClock, idle_time


def test_every_reading_is_the_same_time() -> None:
    clock = ManualClock(t=5.0)
    assert clock() == clock.monotonic() == clock.time() == 5.0


def test_sleeps_advance_and_are_recorded() -> None:
    clock = ManualClock()
    clock.sleep(1.5)
    clock.sleep(-1)  # a negative sleep returns at once, as time.sleep would refuse to wait
    clock.advance(0.5)
    assert clock.t == 2.0 and clock.sleeps == [1.5, -1]


def test_time_never_runs_backwards() -> None:
    with pytest.raises(ValueError):
        ManualClock().advance(-0.1)


async def test_async_sleep_lets_other_tasks_run_without_waiting() -> None:
    clock = ManualClock()
    ran: list[str] = []

    async def other() -> None:
        ran.append("other")

    task = asyncio.create_task(other())
    await clock.async_sleep(30)
    assert ran == ["other"] and clock.t == 30
    await task


def test_idle_time_moves_only_while_every_task_waits_and_restores_the_loop() -> None:
    async def busy_then_waiting() -> None:
        loop = asyncio.get_running_loop()
        waiter = asyncio.create_task(asyncio.wait_for(asyncio.Event().wait(), 0.01))
        await asyncio.sleep(0)  # arms the 10 ms deadline
        spin_until = time.monotonic() + 0.05
        while time.monotonic() < spin_until:  # 50 ms of CPU work, no wait
            pass
        for _ in range(5):  # turns enough for an expired deadline to finish the waiter
            await asyncio.sleep(0)
        assert loop.time() == 0 and not waiter.done()
        with pytest.raises(TimeoutError):
            await waiter  # every task now waits: the clock moves to the deadline
        assert loop.time() == 0.01

    with asyncio.Runner() as runner:
        loop = runner.get_loop()
        with idle_time(loop, ManualClock()):
            runner.run(busy_then_waiting())
        assert "time" not in vars(loop) and "select" not in vars(loop._selector)


async def test_a_pass_under_a_manual_clock_reads_the_org_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the unit fixture leaves the org directory copy's first read due on the
    process clock alone: a manual clock reads lower, the read never comes due, and a
    worker pass that gets no list of refused orgs takes no org's work."""
    monkeypatch.setattr(time, "monotonic", ManualClock().monotonic)
    assert org_registry.gates_locally()
    assert await org_registry.work_refused() == []
