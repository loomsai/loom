"""A compiler-tier pass cancelled at its supervisor deadline or at shutdown kills
the git / harness process it was waiting on: nothing keeps running in the checkout
the next pass reuses."""

from __future__ import annotations

import asyncio
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

import pytest

from server.code.app.index import compiler_tier
from server.code.workers import scip_go_delta as code_scip_go_delta
from server.code.workers import scip_ts_delta as code_scip_ts_delta

_CALLS: dict[str, Callable[[], Coroutine[Any, Any, Any]]] = {
    "git": lambda: compiler_tier.git(Path("."), "fetch"),
    "go_module_dirs": lambda: code_scip_go_delta._module_dirs(Path(".")),
    "go_changed_paths": lambda: code_scip_go_delta._changed_paths(Path("."), "a", "b"),
    "ts_lockfile_changed": lambda: code_scip_ts_delta._lockfile_changed(Path("."), "a", "b"),
}


@pytest.mark.parametrize("name", sorted(_CALLS))
async def test_cancelling_the_wait_kills_the_process(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    real = asyncio.create_subprocess_exec
    procs: list[asyncio.subprocess.Process] = []
    spawned = asyncio.Event()

    async def _sleeper(*_args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
        proc = await real("sleep", "30", stdout=kwargs.get("stdout"), stderr=kwargs.get("stderr"))
        procs.append(proc)
        spawned.set()
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _sleeper)
    call = asyncio.create_task(_CALLS[name]())
    # A call that ends before it spawns raises its own error below, not a timeout here.
    call.add_done_callback(lambda _: spawned.set())
    # Cancelled once the process exists, so the cancel lands in the call's wait: a fixed
    # deadline can land while a loaded machine is still spawning it.
    await asyncio.wait_for(spawned.wait(), 10)
    call.cancel()
    with pytest.raises(asyncio.CancelledError):
        await call
    assert len(procs) == 1
    try:
        async with asyncio.timeout(5):
            await procs[0].wait()
    finally:
        if procs[0].returncode is None:
            procs[0].kill()
            await procs[0].wait()
    assert procs[0].returncode is not None and procs[0].returncode < 0
