"""A live leg runs once more after a transient failure, a runner's or a dropped
connection under whatever error its client raised, while `live_leg_min_ms` is left; it is
still one leg with one audit row. A permanent failure, a timeout, any other OS error, a
rate limit and a deadline are never run again."""

from __future__ import annotations

import asyncio
import itertools
import time
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from clickhouse_connect.driver.exceptions import OperationalError

from server.clients import _vendor, linear
from server.knowledge.app import live_provider_search
from server.live.app import broker
from server.live.domain.model import EngineAnswer, Leg, LegContext, LegFailure, Runner
from server.settings import settings
from tests.fixtures.live.engine import Answer, Fail, RateLimit, ScriptedEngine
from tests.fixtures.live.registrations import leg, reach, registration


@pytest.fixture
def engine() -> ScriptedEngine:
    return ScriptedEngine()


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The subject of every audit row the broker writes."""
    written: list[dict[str, Any]] = []

    async def emit(
        event: str, org: str, namespace: str, actor: str, subjects: list[Any], *_: Any
    ) -> None:
        written.extend(subjects)

    monkeypatch.setattr(broker, "_emit", emit)
    return written


async def _run(engine: Any, reg: Any = None, seconds: float = 3) -> Any:
    one = leg(reg or registration(), engine)
    [result] = await broker.run([one], time.monotonic() + seconds, reach())
    while pending := [t for t in broker._TASKS if not t.done()]:
        await asyncio.gather(*pending, return_exceptions=True)
    return result


async def test_transient_retried_once(engine: ScriptedEngine, rows: list[dict[str, Any]]) -> None:
    engine.script("live:docs", Fail(transient=True), Answer(items=2))
    result = await _run(engine)
    assert (result.state, result.rows) == ("searched", 2)
    assert engine.calls["live:docs"] == 2
    assert result.stats is not None and result.stats.upstream_calls == 2
    assert len(rows) == 1 and rows[0]["state"] == "searched"
    first, second = engine.attempts["live:docs"]
    assert (first.attempt, second.attempt) == (0, 1)
    assert first.nonce != second.nonce
    assert broker._breaker(registration()).consecutive_failures == 0


async def test_second_transient_not_retried(engine: ScriptedEngine) -> None:
    engine.script("live:docs", Fail(transient=True))
    result = await _run(engine)
    assert (result.state, result.reason) == ("unavailable", "upstream_error")
    assert engine.calls["live:docs"] == 2
    # One leg, one breaker verdict.
    assert broker._breaker(registration()).consecutive_failures == 1


def _raised_from(*errors: BaseException) -> BaseException:
    """The first of `errors`, each raised from the next, as a client raises its own."""
    for outer, inner in itertools.pairwise(errors):
        outer.__cause__ = inner
    return errors[0]


def _failing_once(error: Callable[[], BaseException]) -> tuple[Runner, list[int]]:
    """A runner whose first attempt raises `error()` and whose second answers, and the
    attempts it saw."""
    calls: list[int] = []

    async def runner(one: Leg, ctx: LegContext) -> EngineAnswer:
        calls.append(ctx.attempt)
        if not ctx.attempt:
            raise error()
        return EngineAnswer()

    return runner, calls


@pytest.mark.parametrize(
    "error",
    [
        lambda: ConnectionResetError("the peer closed the connection"),
        lambda: _raised_from(_vendor.Unreachable("live search"), httpx.ConnectError("reset")),
        lambda: _raised_from(
            live_provider_search.SearchUnavailable("live source is unavailable"),
            linear.LinearError("search", "unreachable"),
            httpx.RemoteProtocolError("the server closed the connection"),
        ),
    ],
    ids=["bare", "client", "wrapped-client"],
)
async def test_a_dropped_connection_is_retried(error: Callable[[], BaseException]) -> None:
    runner, calls = _failing_once(error)
    assert (await _run(runner)).state == "searched"
    assert calls == [0, 1]


@pytest.mark.parametrize(
    ("error", "state"),
    [
        (
            lambda: _raised_from(_vendor.Unreachable("live search"), httpx.ReadTimeout("slow")),
            "unavailable",
        ),
        # The ClickHouse driver raises this for its own read timeout as well: its runner
        # marks a dropped connection transient itself.
        (lambda: OperationalError("Network Error: timed out reading the response"), "unavailable"),
        (lambda: FileNotFoundError("no such file"), "unavailable"),
        (lambda: LegFailure("rate_limited", None, transient=True, retry_after_s=5), "rate_limited"),
        (
            lambda: _raised_from(
                _vendor.RateLimited("live search", status=429), ConnectionResetError("reset")
            ),
            "rate_limited",
        ),
        (
            lambda: _raised_from(
                live_provider_search.SearchUnavailable("live source is unavailable"),
                linear.RateLimited("search", "http_429", status=429),
            ),
            "rate_limited",
        ),
    ],
    ids=[
        "timeout",
        "driver-network-error",
        "other-os-error",
        "transient-rate-limit",
        "rate-limit-after-reset",
        "wrapped-rate-limit",
    ],
)
async def test_a_timeout_another_error_or_a_rate_limit_is_not_retried(
    error: Callable[[], BaseException], state: str
) -> None:
    runner, calls = _failing_once(error)
    assert (await _run(runner)).state == state
    assert calls == [0]
    # A rate limit, the upstream's own or under a client's error, says nothing of the
    # upstream's health.
    failures = broker._breaker(registration()).consecutive_failures
    assert failures == (0 if state == "rate_limited" else 1)


@pytest.mark.parametrize(
    ("step", "state"),
    [(Fail(cls="other"), "unavailable"), (Fail(), "unavailable"), (RateLimit(5), "rate_limited")],
)
async def test_permanent_not_retried(engine: ScriptedEngine, step: Any, state: str) -> None:
    engine.script("live:docs", step, Answer(items=1))
    result = await _run(engine)
    assert result.state == state
    assert engine.calls["live:docs"] == 1


async def test_no_retry_without_min_ms_left() -> None:
    calls: list[int] = []

    async def runner(one: Leg, ctx: LegContext) -> EngineAnswer:
        calls.append(ctx.attempt)
        # Fail transiently with less than `live_leg_min_ms` left.
        await asyncio.sleep(max(0.0, ctx.remaining_s() - settings.live_leg_min_ms / 2000))
        raise ConnectionResetError("the peer closed the connection")

    result = await _run(runner, seconds=1)
    assert (result.state, result.reason) == ("unavailable", "upstream_error")
    assert calls == [0]
