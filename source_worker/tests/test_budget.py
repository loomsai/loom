"""The pacer a turn's reader steps wait for: the pace a share allows, its end and
renewal, the rate it asks for, a pause the server answers, the rate-limit answers it
reports, a pacer that paces nothing, and the ops' bounds it keeps to. Every wait is on a
scripted clock."""

from __future__ import annotations

import json
import random
import re
from itertools import pairwise
from pathlib import Path
from typing import Any

import pytest
from loom_source_worker.budget import (
    ANSWERS_MAX,
    FEATURE,
    HEADER_NAMES,
    LEASE_S,
    RENEW_HIGH,
    RENEW_LOW,
    VALUE_MAX,
    WANT_FLOOR,
    WANT_MAX,
    Pacer,
    Step,
    observation,
)

_SERVED = frozenset({FEATURE})
_WIRE = json.loads((Path(__file__).parent / "fixtures" / "worker_ops.json").read_text())


class _Clock:
    """A clock that moves only when the pacer sleeps on it."""

    def __init__(self) -> None:
        self.t = 100.0
        self.slept: list[float] = []

    def __call__(self) -> float:
        return self.t

    async def sleep(self, seconds: float) -> None:
        assert seconds >= 0
        self.slept.append(seconds)
        self.t += seconds


def _share(rps: float, ends_in_s: float = 5.0, **fields: Any) -> dict[str, Any]:
    return {"budget": {"rps": rps, "ends_in_s": ends_in_s, **fields}}


def _pacer(clock: _Clock, answer: dict[str, Any] | None = None, seed: int = 1) -> Pacer:
    pacer = Pacer(now=clock, sleep=clock.sleep, rand=random.Random(seed))
    pacer.take(answer if answer is not None else _share(4.0, 100.0), features=_SERVED)
    return pacer


async def _gos(pacer: Pacer, clock: _Clock, count: int) -> list[float]:
    """The clock at each of `count` steps that went."""
    at: list[float] = []
    for _ in range(count):
        assert await pacer.step(deadline=10_000.0) is Step.GO
        at.append(clock.t)
    return at


async def test_the_pace_follows_the_share() -> None:
    """Fails when two steps go closer than one over the share's rate."""
    clock = _Clock()
    pacer = _pacer(clock, _share(4.0, 100.0))
    at = await _gos(pacer, clock, 9)
    assert [round(b - a, 6) for a, b in zip(at, at[1:], strict=False)] == [0.25] * 8


async def test_no_step_goes_past_the_shares_end_without_a_renewal() -> None:
    """Fails when a step goes at or after the share's end: a pause another process
    recorded would not reach the turn."""
    clock = _Clock()
    pacer = _pacer(clock, _share(10.0, 1.0))
    start, went = clock.t, []
    while (step := await pacer.step(deadline=10_000.0)) is Step.GO:
        went.append(clock.t)
    assert step is Step.RENEW
    assert went and all(at < start + 1.0 for at in went)
    # A renewal answered lets the steps go on.
    assert pacer.take(_share(10.0, 1.0))
    assert await pacer.step(deadline=10_000.0) is Step.GO


@pytest.mark.parametrize("seed", range(8))
async def test_a_share_is_renewed_between_60_and_80_percent_of_its_time(seed: int) -> None:
    clock = _Clock()
    pacer = _pacer(clock, _share(100.0, 10.0), seed=seed)
    start = clock.t
    while await pacer.step(deadline=10_000.0) is Step.GO:
        pass
    assert start + 10.0 * RENEW_LOW <= clock.t <= start + 10.0 * RENEW_HIGH + 0.01
    assert pacer.renewal_due()


async def test_the_rate_asked_for_follows_the_reader() -> None:
    """Fails when a share stops growing while the reader uses all of it, or keeps its
    size once the reader is slower."""
    clock = _Clock()
    pacer = _pacer(clock, _share(10.0, 100.0))
    assert pacer.want() == WANT_FLOOR
    await _gos(pacer, clock, 100)  # ten seconds at the share's whole rate
    assert pacer.want() == pytest.approx(12.0, rel=0.05)
    clock.t += 60.0  # the reader stopped
    assert pacer.take(_share(10.0, 100.0))
    await _gos(pacer, clock, 6)
    assert pacer.want() < 2.0


async def test_a_share_slower_than_its_length_renews_once_a_renewal_point() -> None:
    """Fails when a share whose calls are further apart than the share lasts renews again
    at once after each renewal: every renewal is a request to the server, and back to
    back they would run the namespace's bucket dry."""
    clock = _Clock()
    pacer = _pacer(clock, _share(0.1, 5.0))
    renewals: list[float] = []
    went: list[float] = []
    for _ in range(200):
        if await pacer.step(deadline=10_000.0) is Step.GO:
            went.append(clock.t)
        else:
            renewals.append(clock.t)
            assert pacer.take(_share(0.1, 5.0))
    assert clock.t >= 400.0
    assert all(b - a >= 5.0 * RENEW_LOW - 1e-9 for a, b in pairwise(renewals))
    assert all(b - a >= 10.0 - 1e-9 for a, b in pairwise(went))


async def test_a_faster_share_spaces_the_next_call_at_its_own_rate() -> None:
    """Fails when the spacing of a slow share holds the next call back after a renewal
    answered a faster one."""
    clock = _Clock()
    pacer = _pacer(clock, _share(0.1, 5.0))
    assert await pacer.step(deadline=10_000.0) is Step.GO
    assert await pacer.step(deadline=10_000.0) is Step.RENEW
    renewed = clock.t
    assert pacer.take(_share(5.0, 5.0))
    assert await pacer.step(deadline=10_000.0) is Step.GO
    assert clock.t <= renewed + 0.2 + 1e-9


async def test_a_pause_sleeps() -> None:
    clock = _Clock()
    pacer = _pacer(clock, _share(0.0, 30.0, paused_for_s=30.0))
    start = clock.t
    assert await pacer.step(deadline=10_000.0) is Step.RENEW
    assert clock.t >= start + 30.0
    assert pacer.paused_s == pytest.approx(30.0)


async def test_a_zero_share_waits_and_renews_without_a_step() -> None:
    """Fails when a share of 0, which the server answers for one lease under contention
    or when its store did not answer, ends the turn, lets a step go, or renews sooner
    than a granted share of that length would."""
    clock = _Clock()
    pacer = _pacer(clock, _share(0.0, LEASE_S))
    assert await pacer.step(deadline=10_000.0) is Step.RENEW
    assert clock.t >= 100.0 + RENEW_LOW * LEASE_S
    assert await pacer.step(deadline=clock.t) is Step.SPENT


async def test_a_hold_answers_no_share_for_its_time_then_renews() -> None:
    clock = _Clock()
    pacer = _pacer(clock)
    pacer.hold(7.0)
    start = clock.t
    assert await pacer.step(deadline=10_000.0) is Step.RENEW
    assert clock.t == pytest.approx(start + 7.0)


async def test_a_rate_limit_answer_is_reported_once_and_sets_no_pause() -> None:
    """Fails when the upstream's 429 is not carried by the next exchange, is carried
    twice, or holds the steps back itself: the rate limit ends the turn, and only a pause
    the server answers holds a step."""
    clock = _Clock()
    pacer = _pacer(clock)
    pacer.report(observation(429, {"Retry-After": "12", "X-Request-Id": "abc"}))
    assert await pacer.step(deadline=10_000.0) is Step.GO
    assert clock.slept == [] and pacer.paused_s == 0.0
    fields = pacer.fields(renewal=False)
    assert fields == {"rate_limit_answers": [{"status": 429, "headers": {"retry-after": "12"}}]}
    pacer.unsent(fields)  # an exchange that was not answered
    assert pacer.fields(renewal=True)["rate_limit_answers"] == fields["rate_limit_answers"]
    assert pacer.fields(renewal=False) == {}


def test_only_the_allow_listed_headers_leave_the_worker() -> None:
    """Fails when a header outside the allow-list, a value longer than the ops take or
    one with a byte that is not printable ASCII is sent: header values are upstream
    text."""
    seen = observation(
        429,
        {
            "RateLimit-Remaining": "0",
            "Set-Cookie": "session=secret",
            "X-RateLimit-Reset": "9" * (VALUE_MAX + 1),
            "Retry-After": "3\r\n0",
            "ratelimit-policy": "10;w=1",
        },
    )
    assert seen.wire() == {
        "status": 429,
        "headers": {"ratelimit-policy": "10;w=1", "ratelimit-remaining": "0"},
    }
    assert observation(42, {}).status == 429


def _answers(first: int, count: int) -> list[dict[str, Any]]:
    """`count` rate-limit answers, told apart by their Retry-After, from `first` on."""
    return [observation(429, {"Retry-After": str(n)}).wire() for n in range(first, first + count)]


def test_the_queued_answers_keep_the_newest_at_either_overflow() -> None:
    """Fails when the queue grows past what one exchange carries, or when a report and an
    exchange that was not answered drop different ends of it: the newest answers say
    what the upstream asks now."""
    clock = _Clock()
    pacer = _pacer(clock)
    for n in range(ANSWERS_MAX + 5):
        pacer.report(observation(429, {"Retry-After": str(n)}))
    fields = pacer.fields(renewal=False)
    assert fields["rate_limit_answers"] == _answers(5, ANSWERS_MAX)
    assert pacer.fields(renewal=False) == {}
    # Answers met while an exchange was in flight are newer than the ones it carried.
    for n in range(100, 103):
        pacer.report(observation(429, {"Retry-After": str(n)}))
    pacer.unsent(fields)
    kept = pacer.fields(renewal=False)["rate_limit_answers"]
    assert kept == _answers(8, ANSWERS_MAX - 3) + _answers(100, 3)


async def test_a_server_without_shares_paces_nothing() -> None:
    """Fails when a turn against a server that does not list the feature waits, or
    sends a field the server does not read."""
    clock = _Clock()
    for features in (frozenset(), _SERVED):
        pacer = Pacer(now=clock, sleep=clock.sleep)
        # The feature without a share, or a share without the feature, is no share.
        answer = {} if features else _share(1.0)
        assert not pacer.take(answer, features=features)
        assert not pacer.active
        for _ in range(50):
            assert await pacer.step(deadline=10_000.0) is Step.GO
        pacer.report(observation(429, {"retry-after": "60"}))
        assert pacer.fields(renewal=True) == {}
    assert clock.slept == []


async def test_after_off_every_step_goes_at_once() -> None:
    clock = _Clock()
    pacer = _pacer(clock, _share(1.0, 100.0))
    pacer.off()
    for _ in range(50):
        assert await pacer.step(deadline=10_000.0) is Step.GO
    assert pacer.fields(renewal=True) == {}
    assert clock.slept == []


async def test_an_answer_without_a_share_leaves_the_last_to_run_out() -> None:
    """Fails when an answer from a replica that answers no share stops the pacing, or
    extends the share it holds."""
    clock = _Clock()
    pacer = _pacer(clock, _share(10.0, 1.0))
    assert not pacer.take({"status": "ok"})
    assert pacer.active
    while await pacer.step(deadline=10_000.0) is Step.GO:
        pass
    assert clock.t < 101.0


def test_the_bounds_are_the_ops_bounds() -> None:
    """Fails when a bound the pacer keeps to differs from the ops' schemas: the server
    would refuse the whole exchange, the turn's last commit included, and the turn would
    end with no state recorded."""
    printable = "".join(map(chr, range(0x20, 0x7F)))
    for name, op in _WIRE.items():
        fields = op["input"]["properties"]
        want = fields["budget_want_rps"]
        number = next(one for one in want.get("anyOf", [want]) if one.get("type") == "number")
        assert (number["exclusiveMinimum"], number["maximum"]) == (0, WANT_MAX), name
        if "rate_limit_answers" not in fields:
            continue
        assert fields["rate_limit_answers"]["maxItems"] == ANSWERS_MAX, name
        answer = op["input"]["$defs"]["KnowledgeSourceWorkerRateLimitAnswer"]["properties"]
        assert (answer["status"]["minimum"], answer["status"]["maximum"]) == (100, 599)
        headers = answer["headers"]
        assert set(headers["propertyNames"]["enum"]) == HEADER_NAMES, name
        assert headers["maxProperties"] == len(HEADER_NAMES)
        assert headers["additionalProperties"]["maxLength"] == VALUE_MAX
        # Every character a kept value may hold is one the ops take.
        assert re.fullmatch(headers["additionalProperties"]["pattern"], printable)
    taken = {
        name for name, op in _WIRE.items() if "rate_limit_answers" in op["input"]["properties"]
    }
    assert taken == {f"knowledge.source.worker.{op}" for op in ("commit", "put", "renew")}
