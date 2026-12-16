"""`shielded`, a write that runs to its end however often its caller is cancelled, and
`to_its_end`, one its caller also waits for to the end."""

from __future__ import annotations

import asyncio

import anyio
import pytest

from server.core import shielded as shielded_module
from server.core.shielded import drain_waits_for, held, shielded, to_its_end


async def test_a_shielded_write_ends_after_its_caller_is_cancelled() -> None:
    # The caller leaves at the cancel; the write runs on, and the drain at shutdown waits
    # for it.
    started, gate = asyncio.Event(), asyncio.Event()
    done: list[int] = []

    async def write() -> int:
        started.set()
        await gate.wait()
        done.append(1)
        return 1

    async def caller() -> None:
        await shielded(write(), name="t")

    async with anyio.create_task_group() as tg:
        tg.start_soon(caller)
        await started.wait()
        tg.cancel_scope.cancel()
    assert done == []
    gate.set()
    assert await shielded_module.drain(timeout_s=1) == []
    assert done == [1]


async def test_the_drain_waits_for_a_write_a_write_starts() -> None:
    # The first write starts the second as it ends: the drain looks again, its one
    # deadline counting for both.
    gate = asyncio.Event()
    done: list[str] = []

    async def second() -> None:
        await gate.wait()
        done.append("second")

    async def first() -> None:
        asyncio.ensure_future(shielded(second(), name="second"))
        await asyncio.sleep(0)  # the second is running

    started = asyncio.ensure_future(shielded(first(), name="first"))
    await asyncio.sleep(0)
    asyncio.get_running_loop().call_later(0.05, gate.set)
    assert await shielded_module.drain(timeout_s=1) == []
    assert done == ["second"]
    await started


async def test_the_drain_waits_for_a_block_whose_write_follows() -> None:
    # A request whose write starts only once something it awaits first has ended.
    gate = asyncio.Event()

    async def request() -> None:
        with drain_waits_for("request"):
            await gate.wait()

    task = asyncio.ensure_future(request())
    await asyncio.sleep(0)
    assert await shielded_module.drain(timeout_s=0.05) == ["request"]
    gate.set()
    await task
    assert await shielded_module.drain(timeout_s=1) == []


async def test_the_drain_waits_for_a_held_task_its_caller_gave_up_on() -> None:
    # The caller bounds its own wait and cancels the task without waiting for it; the
    # task's unwinding is still the drain's to wait for.
    started, gate = asyncio.Event(), asyncio.Event()
    unwound: list[str] = []

    async def write() -> None:
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            await gate.wait()
            unwound.append("write")

    task = held(write(), name="held")
    await started.wait()
    done, _ = await asyncio.wait({task}, timeout=0.01)
    assert not done
    task.cancel()
    assert await shielded_module.drain(timeout_s=0.05) == ["held"]
    gate.set()
    assert await shielded_module.drain(timeout_s=1) == []
    assert unwound == ["write"] and task.cancelled()


async def test_a_shielded_write_answers_what_it_returns() -> None:
    async def write() -> int:
        return 7

    assert await shielded(write(), name="t") == 7


async def test_it_answers_what_the_write_returns() -> None:
    async def write() -> int:
        return 7

    assert await to_its_end(write(), name="t") == 7


async def test_repeated_cancels_wait_for_the_end_then_raise() -> None:
    gate = asyncio.Event()
    done: list[bool] = []

    async def write() -> None:
        await gate.wait()
        done.append(True)

    caller = asyncio.create_task(to_its_end(write(), name="t"))
    await asyncio.sleep(0)
    for _ in range(3):
        caller.cancel()
        await asyncio.sleep(0)
    assert not caller.done()
    gate.set()
    with pytest.raises(asyncio.CancelledError):
        await caller
    assert done == [True]


async def test_a_failing_write_raises_its_error() -> None:
    async def write() -> None:
        raise ValueError("no")

    with pytest.raises(ValueError, match="no"):
        await to_its_end(write(), name="t")


async def test_a_write_that_fails_after_a_cancel_raises_the_cancel() -> None:
    gate = asyncio.Event()

    async def write() -> None:
        await gate.wait()
        raise ValueError("the take-back failed")

    caller = asyncio.create_task(to_its_end(write(), name="t"))
    await asyncio.sleep(0)
    caller.cancel()
    await asyncio.sleep(0)
    gate.set()
    with pytest.raises(asyncio.CancelledError) as raised:
        await caller
    assert isinstance(raised.value.__cause__, ValueError)


def test_an_anyio_cancel_waits_for_the_end_without_spinning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # anyio delivers a scope's cancel again at every await; the wait must not wake each time.
    waits = 0
    real_wait, real_shield = asyncio.wait, asyncio.shield

    async def counted_wait(*args: object, **kwargs: object) -> object:
        nonlocal waits
        waits += 1
        return await real_wait(*args, **kwargs)  # type: ignore[arg-type]

    def counted_shield(task: object) -> object:
        nonlocal waits
        waits += 1
        return real_shield(task)  # type: ignore[arg-type]

    monkeypatch.setattr(shielded_module.asyncio, "wait", counted_wait)
    monkeypatch.setattr(shielded_module.asyncio, "shield", counted_shield)
    finished: list[bool] = []

    async def write() -> None:
        await asyncio.sleep(0.1)
        finished.append(True)

    async def main() -> None:
        async with anyio.create_task_group() as group:

            async def caller() -> None:
                with pytest.raises(asyncio.CancelledError):
                    await to_its_end(write(), name="t")
                assert finished == [True]

            group.start_soon(caller)
            await anyio.sleep(0.01)
            group.cancel_scope.cancel()

    anyio.run(main)
    assert finished == [True] and waits <= 3
