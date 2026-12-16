"""A pass still running a second before its deadline logs where each of its tasks waits."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator

import pytest

from server.knowledge.app import private_sync
from server.workers import pass_context, supervisor
from server.workers import pass_waits as waits
from server.workers.registry import WorkerSpec

WAIT_LINE = "pass near its deadline waits in"
LEAD = 0.1  # the lead before the deadline, shortened from a second for the test


@pytest.fixture(autouse=True)
def _short_lead(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(supervisor, "_WAITS_LEAD_S", LEAD)


async def _stuck_read(gate: asyncio.Event) -> None:
    await gate.wait()


async def _lane(gate: asyncio.Event) -> None:
    await _stuck_read(gate)


async def _nested(gate: asyncio.Event, depth: int) -> None:
    if depth:
        await _nested(gate, depth - 1)
    else:
        await gate.wait()


def _stuck_pass(gate: asyncio.Event, private: bool = False) -> WorkerSpec:
    async def private_lane() -> None:
        with private_sync.scope():
            await _lane(gate)

    async def run() -> None:
        async with asyncio.TaskGroup() as tg:
            tg.create_task(private_lane() if private else _lane(gate), name="lane-1")
            tg.create_task(asyncio.sleep(3600), name="lane-2")

    return WorkerSpec("demo", 3600, run)


async def _run(spec: WorkerSpec, deadline: float) -> None:
    ctx = pass_context.begin(spec.name)
    await supervisor._bounded_pass(spec, ctx, deadline)


def _waits(caplog: pytest.LogCaptureFixture) -> list[str]:
    lines = [r for r in caplog.records if WAIT_LINE in r.getMessage()]
    assert all(r.levelno == logging.WARNING for r in lines)
    return [r.getMessage() for r in lines]


async def _other_pass(gate: asyncio.Event) -> None:
    pass_context.begin("other-worker")  # another worker's pass, running at the same time
    await gate.wait()


async def test_a_pass_at_its_deadline_logs_where_its_tasks_wait(
    caplog: pytest.LogCaptureFixture,
) -> None:
    gate = asyncio.Event()
    other = asyncio.create_task(_other_pass(gate), name="other-pass")
    caplog.set_level(logging.WARNING, logger=supervisor.log.name)
    with pytest.raises(TimeoutError):
        await asyncio.create_task(_run(_stuck_pass(gate), 0.3), name="supervisor")
    gate.set()
    await other
    lines = [line.split(WAIT_LINE, 1)[1].strip() for line in _waits(caplog)]
    # the supervisor's chain first; one line per chain; no task of the other pass
    assert [line.split(":", 1)[0] for line in lines] == [
        "1 task(s) (supervisor)",
        "1 task(s) (lane-1)",
        "1 task(s) (lane-2)",
    ]
    assert "_stuck_pass.<locals>.run" in lines[0]
    # outermost first, down to the coroutine that awaits the primitive
    chain = lines[1].split(": ", 1)[1].split(" -> ")
    assert [c.rsplit(" ", 1)[-1] for c in chain] == ["_lane", "_stuck_read", "Event.wait"]


async def test_tasks_waiting_in_one_place_share_a_line_and_the_chains_are_capped(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(waits, "_MAX_LINES", 3)
    gate = asyncio.Event()

    async def run() -> None:
        async with asyncio.TaskGroup() as tg:
            for n in range(40):  # 40 lanes waiting in one place
                tg.create_task(_lane(gate), name=f"lane-{n:02}")
            for depth in range(1, 5):  # four lanes, each waiting somewhere else
                tg.create_task(_nested(gate, depth), name=f"deep-{depth}")

    caplog.set_level(logging.WARNING, logger=supervisor.log.name)
    with pytest.raises(TimeoutError):
        await asyncio.create_task(_run(WorkerSpec("demo", 3600, run), 0.3), name="supervisor")
    lines = [line.split(WAIT_LINE, 1)[1].strip() for line in _waits(caplog)]
    assert lines[0].startswith("1 task(s) (supervisor)")
    assert lines[1].startswith("40 task(s) (lane-00, lane-01, lane-02, ...)")
    assert lines[2].startswith("1 task(s) (deep-")
    assert lines[3] == "3 more chains"


async def test_a_pass_that_ends_in_time_logs_no_waits(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING, logger=supervisor.log.name)

    async def quick() -> None:
        return None

    await asyncio.create_task(_run(WorkerSpec("demo", 3600, quick), 0.3))
    await asyncio.sleep(0.3)  # past the instant the hook was due
    assert _waits(caplog) == []


async def test_a_private_pass_logs_no_waits(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger=supervisor.log.name)
    # a lane in a private scope makes the whole pass private
    with pytest.raises(TimeoutError):
        await asyncio.create_task(_run(_stuck_pass(asyncio.Event(), private=True), 0.3))
    assert _waits(caplog) == []


async def test_a_deadline_within_the_lead_logs_no_waits(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.WARNING, logger=supervisor.log.name)
    with pytest.raises(TimeoutError):
        await asyncio.create_task(_run(_stuck_pass(asyncio.Event()), LEAD / 2))
    assert _waits(caplog) == []


async def test_a_deep_chain_keeps_its_innermost_frames() -> None:
    gate = asyncio.Event()

    async def run() -> None:
        await _nested(gate, 100)

    async def pass_() -> None:
        ctx = pass_context.begin("demo")
        task = asyncio.create_task(run(), name="deep")
        await asyncio.sleep(0)
        lines, more = waits.pass_waits(ctx, task)
        assert more == 0 and lines[0].startswith("1 task(s) (deep): ")
        chain = lines[0].split(": ", 1)[1].split(" -> ")
        # 1 + 101 + Event.wait frames: the outermost 39 are left out, named by a marker
        assert chain[0] == "... 39 outer frames" and len(chain) == 65
        assert chain[-1].endswith("Event.wait")
        gate.set()
        await task

    await asyncio.create_task(pass_())


async def test_a_chain_ends_where_it_enters_a_context_manager_or_steps_a_generator() -> None:
    gate = asyncio.Event()

    @contextlib.asynccontextmanager
    async def held() -> AsyncIterator[None]:
        await gate.wait()
        yield

    async def rows() -> AsyncIterator[int]:
        await gate.wait()
        yield 1

    async def enter() -> None:
        async with held():
            pass

    async def step() -> None:
        async for _ in rows():
            pass

    async def pass_() -> None:
        ctx = pass_context.begin("demo")
        entering = asyncio.create_task(enter(), name="enter")
        stepping = asyncio.create_task(step(), name="step")
        await asyncio.sleep(0)
        lines, _ = waits.pass_waits(ctx, None)
        chains = {line.split(" (", 1)[1].split(")", 1)[0]: line for line in lines}
        # the generator's own frame is out of reach: the chain names the line that enters
        # or steps it
        assert chains["enter"].split(" -> ")[-1].endswith("__aenter__")
        assert chains["enter"].split(" -> ")[-2].endswith("enter")
        assert chains["step"].split(" -> ")[-1].endswith("step")
        gate.set()
        await asyncio.gather(entering, stepping)

    await asyncio.create_task(pass_())
