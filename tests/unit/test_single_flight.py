"""Callers that ask for a key while its task runs share that task's answer, and one that
stops waiting does not cancel the task the others share (`server.core.single_flight`). A
caller that asks for a task younger than its `max_age_s` starts its own when the running
one is older, and the callers after it join that one."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from typing import Any

from server.core.single_flight import SingleFlight
from tests.unit.clock_fake import ManualClock


def test_concurrent_callers_of_one_key_share_one_task() -> None:
    calls: list[str] = []
    flights: SingleFlight[str, str] = SingleFlight()

    async def make() -> str:
        calls.append("x")
        await asyncio.sleep(0.01)
        return "answer"

    async def run() -> list[str]:
        return list(await asyncio.gather(*(flights.run("k", make) for _ in range(5))))

    assert asyncio.run(run()) == ["answer"] * 5 and calls == ["x"]
    asyncio.run(run())
    assert calls == ["x", "x"], "nothing is kept past the task"


def test_a_cancelled_first_caller_does_not_cancel_the_task_the_others_share() -> None:
    """A caller whose deadline passed is cancelled mid-task; a caller sharing that task must
    still get the answer, not a CancelledError."""
    flights: SingleFlight[str, str] = SingleFlight()

    async def make() -> str:
        await asyncio.sleep(0.02)
        return "answer"

    async def run() -> str:
        first = asyncio.ensure_future(flights.run("k", make))
        await asyncio.sleep(0)
        second = asyncio.ensure_future(flights.run("k", make))
        await asyncio.sleep(0)
        first.cancel()
        got = await second
        assert first.cancelled()
        assert not flights._running and not flights._began, "the finished task leaves both tables"
        return got

    assert asyncio.run(run()) == "answer"


def test_a_started_task_runs_without_its_starter_waiting_and_is_shared() -> None:
    calls: list[str] = []
    flights: SingleFlight[str, str] = SingleFlight()

    async def make() -> str:
        calls.append("x")
        return "answer"

    async def run() -> str:
        assert not flights.running("k")
        started = flights.start("k", make)
        assert flights.running("k")
        assert flights.start("k", make) is started  # running: the same task
        answer = await flights.run("k", make)
        assert not flights.running("k")
        return answer

    assert asyncio.run(run()) == "answer" and calls == ["x"]


def test_a_task_too_old_to_join_runs_on_beside_the_new_one() -> None:
    clock = ManualClock(t=100.0)
    flights: SingleFlight[str, str] = SingleFlight(clock)
    gates = {"old": asyncio.Event(), "new": asyncio.Event()}

    def maker(name: str) -> Callable[[], Coroutine[Any, Any, str]]:
        async def make() -> str:
            await gates[name].wait()
            return name

        return make

    async def run() -> None:
        old = flights.start("k", maker("old"))
        clock.advance(5)
        assert flights.running("k", max_age_s=6) is old
        assert flights.start("k", maker("new"), max_age_s=6) is old
        assert flights.running("k", max_age_s=5) is None
        new = flights.start("k", maker("new"), max_age_s=5)
        assert new is not old
        assert flights.start("k", maker("other")) is new, "later callers join the new task"
        gates["old"].set()
        assert await old == "old"
        assert flights.running("k") is new, "the old task's end leaves the new one in place"
        gates["new"].set()
        assert await new == "new"
        assert flights.running("k") is None

    asyncio.run(run())
