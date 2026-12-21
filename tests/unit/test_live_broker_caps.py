"""A process runs at most a registration's `max_in_flight` legs of it at once, a limit it
never divides among processes: a leg past it waits for a slot, and reads `skipped: budget`
once too little time is left, while a full registration holds back no other one."""

from __future__ import annotations

import time

import pytest

from server.live.app import broker
from server.settings import settings
from tests.fixtures.live.engine import Hang, ScriptedEngine
from tests.fixtures.live.registrations import leg, reach, registration


@pytest.mark.parametrize("processes", [1, 4])
async def test_per_registration_cap(processes: int, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("server.core.ratelimit.effective_divisor", lambda shared=False: processes)
    engine = ScriptedEngine()
    regs = [registration(name, max_in_flight=2) for name in ("r1", "r2")]
    legs = [leg(reg, engine, leg_id=f"{reg.source_name}-{n}") for reg in regs for n in range(3)]
    for one in legs:
        engine.script(one.id, Hang())
    began = time.monotonic()
    results = await broker.run(legs, began + 0.5, reach())
    states = {r.id: (r.state, r.reason) for r in results}
    for name in ("r1", "r2"):
        assert [states[f"{name}-{n}"] for n in range(3)] == [
            ("cut_off", "deadline"),
            ("cut_off", "deadline"),
            ("skipped", "budget"),
        ]
        assert engine.calls[f"{name}-2"] == 0
    # The legs left waiting gave up once less than `live_leg_min_ms` was left.
    waited = [r for r in results if r.state == "skipped"]
    for r in waited:
        assert r.stats is not None
        assert r.stats.elapsed_ms / 1000 == pytest.approx(
            0.5 - 0.05 - settings.live_leg_min_ms / 1000, abs=0.1
        )
