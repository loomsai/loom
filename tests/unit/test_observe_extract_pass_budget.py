"""An observe_extract pass takes no session past half its deadline, which leaves the
session in flight the second half to finish, so the supervisor does not cut it."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any

from server.memory.workers import observe_extract
from server.workers.registry import pass_deadline_seconds
from tests.unit.clock_fake import ManualClock


def test_a_pass_takes_no_session_past_half_its_deadline(monkeypatch) -> None:
    clock = ManualClock(t=1000.0)
    half = pass_deadline_seconds("observe_extract") / 2
    ready = [{"org": "o", "namespace": "ns", "agent": "a", "session_id": s} for s in "abc"]
    distilled: list[str] = []

    async def sessions(cfg: Any, ch: Any, **_: object) -> list[dict[str, Any]]:
        return ready

    async def observations(session: Any, cfg: Any, ch: Any) -> list[Any]:
        return [SimpleNamespace(memory_key="obs:1", actor="", version=1, sensitivity="", value="v")]

    async def distill(session: Any, observations: Any) -> Any:
        distilled.append(session["session_id"])
        clock.advance(half - 1)  # the second session starts a second before half
        return SimpleNamespace(written=1, observations=1, events=0, extra_failures=[])

    monkeypatch.setattr(time, "monotonic", clock.monotonic)
    monkeypatch.setattr("server.core.ch.get_client", lambda: None)
    monkeypatch.setattr(observe_extract, "find_ready_sessions", sessions)
    monkeypatch.setattr(observe_extract, "_load_session_observations", observations)
    monkeypatch.setattr(observe_extract, "_distill_session", distill)
    result = asyncio.run(observe_extract.run_pass())
    assert distilled == ["a", "b"] and result.distilled_count == 2
