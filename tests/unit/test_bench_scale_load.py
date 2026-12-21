"""bench/scale_load.py: the open-loop schedule, its rate check, the quantile interval and
a bar's verdict, and a call's outcome. No server, no store."""

from __future__ import annotations

import asyncio
import math

import httpx
import pytest

from bench.scale_load import (
    LoopResult,
    bar_verdict,
    bounded_samples,
    call_outcome,
    open_loop,
    open_loop_at,
    quantile_ci,
    rate_shortfall,
    schedule,
)


def test_a_schedule_spaces_each_piece_evenly_from_its_own_start() -> None:
    times = schedule([(2.0, 2.0), (1.0, 4.0), (1.0, 0.0), (1.0, 1.0)])
    assert times == [0.0, 0.5, 1.0, 1.5, 2.0, 2.25, 2.5, 2.75, 4.0]
    # A rate that does not divide the seconds rounds to the nearest whole count.
    assert len(schedule([(1800.0, 3.0 / 0.6)])) == 9000


def test_an_open_loop_at_its_cap_skips_and_counts_and_falls_short() -> None:
    async def slow(_i: int) -> None:
        await asyncio.sleep(0.05)

    times = [i / 200 for i in range(40)]
    r = asyncio.run(open_loop_at(times, 2, slow, span_s=0.2))
    assert r.scheduled == 40 and r.started + r.skipped == 40
    assert r.skipped > 0
    assert r.achieved_rate < r.scheduled_rate
    assert rate_shortfall(r)


def test_a_stopped_loop_starts_nothing_more() -> None:
    sent: list[int] = []
    seen: list[bool] = []

    class Stop(asyncio.Event):
        """An event that records each answer the loop reads from it before a start."""

        def is_set(self) -> bool:
            seen.append(super().is_set())
            return seen[-1]

    async def go() -> LoopResult:
        stop = Stop()

        async def send(i: int) -> None:
            sent.append(i)
            if i == 2:
                stop.set()

        # Three sends due at once, then a gap in which they run and the third sets `stop`.
        return await open_loop_at([0.0] * 3 + [0.2] * 7, 10, send, span_s=0.4, stop=stop)

    r = asyncio.run(go())
    assert r.started >= 3 and sent == list(range(r.started))
    # Every send it started was started before it read `stop` set, and none after.
    assert seen == [False] * r.started + [True]
    assert r.skipped == 10 - r.started


def test_a_window_reads_its_part_of_the_schedule_alone() -> None:
    due = (0.0, 0.5, 1.0, 1.5)
    r = LoopResult(4, 3, 1, 2.0, 1.6, 0.0, due, (0.01, 0.52, None, 1.6))
    first, second = r.window(0.0, 1.0), r.window(1.0, 2.0)
    assert (first.scheduled, first.started, first.skipped) == (2, 2, 0)
    assert first.scheduled_rate == 2.0 and first.lag_p99_ms == pytest.approx(20.0)
    assert (second.scheduled, second.started, second.skipped) == (2, 1, 1)
    assert second.took_s == pytest.approx(0.6) and second.achieved_rate == 1.0


def test_the_rate_check_allows_five_percent() -> None:
    def loop(started: int) -> LoopResult:
        return LoopResult(100, started, 100 - started, 10.0, 10.0, 0.0)

    assert rate_shortfall(loop(96)) == ""
    assert rate_shortfall(loop(94)) == (
        "achieved 9.40/s is more than 5% below the scheduled 10.00/s"
    )


def test_open_loop_keeps_its_answer() -> None:
    async def send(_i: int) -> None:
        return None

    skipped, took = asyncio.run(open_loop(5, 100.0, 4, send))
    assert skipped == 0
    assert 0.03 <= took < 1.0
    assert asyncio.run(open_loop(1, 10.0, 4, send))[0] == 0


def test_every_arrival_is_counted_over_the_span_it_is_given() -> None:
    async def send(_i: int) -> None:
        return None

    r = asyncio.run(open_loop_at([0.0], 4, send, span_s=0.1))
    assert (r.scheduled, r.started, r.span_s) == (1, 1, 0.1)
    # Arrivals due at the same last offset are all inside the span they are given.
    r = asyncio.run(open_loop_at([0.0, 0.02, 0.02], 4, send, span_s=0.04))
    assert (r.scheduled, r.started) == (3, 3)


def test_the_quantile_interval_brackets_the_point_by_order_statistics() -> None:
    # The sorted samples indexed from 0: x[floor(950 - 13.5)] and x[ceil(950 + 13.5)].
    low, point, high = quantile_ci(range(1, 1001), 0.95)
    assert (low, point, high) == (937, 950, 965)
    # An index past the samples leaves the high end unbounded, and one before them the low.
    assert quantile_ci([float(x) for x in range(10, 0, -1)], 0.95) == (9.0, 10.0, math.inf)
    assert quantile_ci([7.0], 0.5) == (-math.inf, 7.0, math.inf)
    with pytest.raises(ValueError):
        quantile_ci([], 0.5)


def test_a_bar_passes_fails_or_is_unresolved_by_the_interval() -> None:
    fast = [float(x) for x in range(1, 1001)]
    assert bar_verdict(fast, 0.95, 1000)[0] == "pass"
    assert bar_verdict(fast, 0.95, 900)[0] == "fail"
    verdict, reason = bar_verdict(fast, 0.95, 950)
    assert verdict == "unresolved"
    assert reason == "p95 950 ms, 95% interval [937, 965] ms, bar 950 ms"
    assert bar_verdict([], 0.95, 1000) == ("withheld", "no answered call to judge")
    # Too few samples to bound the high end pass no bar: a p95 needs 110, a p99 563.
    assert bar_verdict([10.0], 0.95, 1000) == (
        "unresolved",
        "p95 10 ms, 95% interval [10, inf] ms, bar 1,000 ms",
    )
    assert bar_verdict([10.0] * 109, 0.95, 1000)[0] == "unresolved"
    assert bar_verdict([10.0] * 110, 0.95, 1000)[0] == "pass"
    assert bar_verdict([10.0] * 562, 0.99, 1000)[0] == "unresolved"
    assert bar_verdict([10.0] * 563, 0.99, 1000)[0] == "pass"


def test_the_fewest_samples_that_bound_a_quantile_are_where_its_high_end_turns_finite() -> None:
    assert (bounded_samples(0.95), bounded_samples(0.99)) == (110, 563)
    for q in (0.5, 0.95, 0.99):
        n = bounded_samples(q)
        assert quantile_ci(range(n - 1), q)[2] == math.inf
        assert quantile_ci(range(n), q)[2] < math.inf
    with pytest.raises(ValueError):
        bounded_samples(1.0)  # its high end is never bounded


def _answer(status: int, detail: dict[str, object] | None = None) -> httpx.Response:
    return httpx.Response(status, json={"detail": detail} if detail is not None else {})


def test_a_refusal_names_its_tier_or_its_code() -> None:
    assert call_outcome(_answer(200)) == "ok"
    assert call_outcome(_answer(429, {"code": "RATE_LIMITED", "tier": "org"})) == "429:org"
    # A 429 that names no tier keeps its code: an admission limit is told from a bucket.
    assert call_outcome(_answer(429, {"code": "RATE_LIMITED"})) == "429:RATE_LIMITED"
    assert call_outcome(_answer(429, {"code": "SERVER_BUSY"})) == "429:SERVER_BUSY"
    assert call_outcome(httpx.Response(429, text="slow down")) == "429:unknown"
    assert call_outcome(_answer(503, {"code": "OVERLOADED"})) == "503:OVERLOADED"
    assert call_outcome(httpx.Response(502, text="bad gateway")) == "502:"
