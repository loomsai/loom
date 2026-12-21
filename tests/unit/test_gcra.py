"""The upstream budget's pure decision (server/core/gcra.py): the rate, GCRA admission and
its refusals, pauses, holds, weighted fair shares with lending, the learned rate, header
parsing, the row's bounds and its JSON. Simulated time only."""

from __future__ import annotations

import math
import random
from collections import defaultdict
from dataclasses import replace

import pytest

from server.core import gcra
from server.core.gcra import EMPTY, Admit, Caller, Hold, Observation, Policy, Refuse, Share

NOW = 1_700_000_000.0
LIVE_A = Caller("live:a", "live", 1.0)
SYNC = Caller("sync", "sync", 1.0)


def policy(
    declared: float | None = 10.0,
    *,
    burst: float | None = None,
    fair_share: bool = True,
    unknown: float = 5.0,
    lease_s: float = 5.0,
) -> Policy:
    return Policy(unknown, lease_s, fair_share, declared, burst)


def admitted(state: gcra.State, caller: Caller, now: float, pol: Policy) -> gcra.State | None:
    verdict = gcra.decide(state, caller, 1, now, pol)
    return verdict.state if isinstance(verdict, Admit) else None


# -- the rate --------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "declared,header,learned,expected",
    [
        (None, None, None, 5.0),  # neither: the unknown rate
        (10.0, None, None, 10.0),
        (None, 4.0, None, 4.0),
        (10.0, 4.0, None, 4.0),  # the lower of declared and header
        (4.0, 10.0, None, 4.0),
        (10.0, 4.0, 2.5, 2.5),  # then the learned rate under it
        (10.0, None, 20.0, 10.0),  # never above the cap
    ],
)
def test_rate_is_the_lowest_known_limit_then_the_learned_rate(
    declared: float | None, header: float | None, learned: float | None, expected: float
) -> None:
    state = replace(EMPTY, header_rps=header, learned_rps=learned)
    assert gcra.rate(state, policy(declared)) == expected


# -- admission -------------------------------------------------------------------------------


def test_an_idle_key_admits_a_burst_then_refuses_for_one_emission_interval() -> None:
    pol = policy(10.0)
    state = EMPTY
    for _ in range(10):  # B = R × 1 s
        verdict = gcra.decide(state, LIVE_A, 1, NOW, pol)
        assert isinstance(verdict, Admit)
        state = verdict.state
    verdict = gcra.decide(state, LIVE_A, 1, NOW, pol)
    assert isinstance(verdict, Refuse) and verdict.reason == "rate_limited"
    assert verdict.retry_after_s == pytest.approx(0.1, abs=1e-5)
    assert verdict.state is None  # the caller's mark is fresh: nothing to write


def test_a_draw_of_n_takes_n_emission_intervals() -> None:
    verdict = gcra.decide(EMPTY, LIVE_A, 4, NOW, policy(10.0))
    assert isinstance(verdict, Admit) and verdict.tokens == 4
    assert verdict.state.tat == pytest.approx(NOW + 0.4)


@pytest.mark.parametrize("learned", [None, 100.0])
def test_pause_refuses_whatever_the_rate(learned: float | None) -> None:
    state = replace(EMPTY, paused_until=NOW + 30, learned_rps=learned)
    verdict = gcra.decide(state, LIVE_A, 1, NOW, policy(1000.0))
    assert isinstance(verdict, Refuse) and verdict.reason == "paused"
    assert verdict.retry_after_s == pytest.approx(30.0)
    assert verdict.state is not None and "live:a" in verdict.state.shares  # a seen mark only
    assert verdict.state.tat == EMPTY.tat


def test_a_refusal_writes_only_a_stale_seen_mark() -> None:
    pol = policy(1.0, burst=1.0, lease_s=1.0)
    state = admitted(EMPTY, LIVE_A, NOW, pol)
    assert state is not None
    early = gcra.decide(state, LIVE_A, 1, NOW + 0.1, pol)
    assert isinstance(early, Refuse) and early.state is None
    later = gcra.decide(state, LIVE_A, 1, NOW + 0.9, pol)  # its mark is older than lease / 2
    assert isinstance(later, Refuse) and later.state is not None
    assert later.state.shares["live:a"].seen == NOW + 0.9
    assert later.state.tat == state.tat


def test_holds_take_their_rate_from_the_per_call_draws() -> None:
    held = replace(EMPTY, holds={"turn-1": Hold("sync", 6.0, NOW + 5)})
    pol = policy(10.0, fair_share=False)
    verdict = gcra.decide(held, LIVE_A, 1, NOW, pol)
    assert isinstance(verdict, Admit)
    assert verdict.state.tat == pytest.approx(NOW + 0.25)  # Ra = 4
    full = replace(
        EMPTY,
        holds={"turn-1": Hold("sync", 6.0, NOW + 5), "turn-2": Hold("sync", 4.0, NOW + 3)},
    )
    refused = gcra.decide(full, LIVE_A, 1, NOW, pol)
    assert isinstance(refused, Refuse) and refused.reason == "rate_limited"
    assert refused.retry_after_s == pytest.approx(3.0)  # until the earliest hold ends
    expired = replace(EMPTY, holds={"turn-1": Hold("sync", 10.0, NOW - 1)})
    assert isinstance(gcra.decide(expired, LIVE_A, 1, NOW, pol), Admit)


# -- fair shares -----------------------------------------------------------------------------


def _offer(
    callers: dict[str, tuple[Caller, float]], seconds: float, pol: Policy, step: float = 0.01
) -> dict[str, list[float]]:
    """Each caller offers its rate for `seconds` of simulated time from NOW: it draws at
    each of its arrivals and, refused, at its retry time; the admitted times by principal."""
    state = EMPTY
    due = {name: NOW for name in callers}
    got: dict[str, list[float]] = defaultdict(list)
    t = NOW
    while t < NOW + seconds:
        for name, (caller, offered) in callers.items():
            while due[name] <= t:
                verdict = gcra.decide(state, caller, 1, t, pol)
                if isinstance(verdict, Admit):
                    state = verdict.state
                    got[name].append(t)
                    due[name] += 1.0 / offered
                else:
                    if verdict.state is not None:
                        state = verdict.state
                    due[name] = max(due[name], t + verdict.retry_after_s)
                    break
        t += step
    return got


def _per_window(times: list[float], window: float, seconds: float) -> list[int]:
    counts = [0] * int(seconds // window)
    for t in times:
        i = int((t - NOW) // window)
        if i < len(counts):
            counts[i] += 1
    return counts


def test_fair_share_two_principals() -> None:
    got = _offer({"a": (LIVE_A, 30.0), "s": (SYNC, 30.0)}, 180.0, policy(10.0))
    for name in ("a", "s"):
        assert min(_per_window(got[name], 60.0, 180.0)) >= 0.95 * 300, name
    heavy = Caller("sync", "sync", 3.0)
    got = _offer({"a": (LIVE_A, 30.0), "s": (heavy, 30.0)}, 120.0, policy(10.0))
    assert len(got["s"]) / 120 == pytest.approx(7.5, rel=0.05)
    assert len(got["a"]) / 120 == pytest.approx(2.5, rel=0.05)


def test_one_active_principal_takes_the_whole_rate_and_an_idle_one_stops_counting() -> None:
    pol = policy(10.0)
    got = _offer({"a": (LIVE_A, 30.0)}, 60.0, pol)
    assert len(got["a"]) == pytest.approx(600, abs=11)
    # sync drew once and went quiet: after two leases it no longer holds a share.
    state = admitted(EMPTY, SYNC, NOW, pol)
    assert state is not None
    later = NOW + 2 * pol.lease_s + 0.1
    assert gcra.active_principals(state, later, pol.lease_s) == 0
    for i in range(10):  # the whole burst, back to back
        verdict = gcra.decide(state, LIVE_A, 1, later, pol)
        assert isinstance(verdict, Admit), i
        state = verdict.state
    assert "sync" not in state.shares


def test_an_over_share_caller_is_admitted_on_an_idle_key_with_a_burst_of_one() -> None:
    pol = policy(10.0, burst=1.0)
    state = replace(EMPTY, shares={"sync": Share(1.0, "sync", NOW, NOW + 100.0)})
    over = replace(state, shares={**state.shares, "live:a": Share(1.0, "live", NOW, NOW + 50.0)})
    verdict = gcra.decide(over, LIVE_A, 1, NOW, pol)
    assert isinstance(verdict, Admit)


def test_a_caller_past_its_share_waits_for_half_the_headroom() -> None:
    pol = policy(10.0)
    share = Share(1.0, "live", NOW, NOW + 10.0)  # far past its share of 5 a second
    state = replace(
        EMPTY,
        tat=NOW + 0.5,  # half the burst used
        shares={"live:a": share, "sync": Share(1.0, "sync", NOW, NOW)},
    )
    verdict = gcra.decide(state, LIVE_A, 1, NOW, pol)
    assert isinstance(verdict, Refuse) and verdict.reason == "rate_limited"
    # The level-½ test passes once tat - now ≤ (1 + ½·9)·T - T, at 0.05 s.
    assert verdict.retry_after_s == pytest.approx(0.05, abs=1e-5)
    sync = gcra.decide(state, SYNC, 1, NOW, pol)
    assert isinstance(sync, Admit)


# -- reservations ----------------------------------------------------------------------------


def test_reserve_grants_nothing_during_a_pause() -> None:
    state = replace(EMPTY, paused_until=NOW + 30)
    rps, until, new = gcra.reserve(state, SYNC, "turn-1", 5.0, NOW, policy(10.0))
    assert rps == 0.0 and until == NOW + 30
    assert "turn-1" not in new.holds


def test_two_sync_holders_share_the_sync_share() -> None:
    pol = policy(10.0)
    state = replace(EMPTY, shares={"live:a": Share(1.0, "live", NOW, NOW)})
    rps1, _, state = gcra.reserve(state, SYNC, "turn-1", 10.0, NOW, pol)
    rps2, _, state = gcra.reserve(state, SYNC, "turn-2", 10.0, NOW, pol)
    assert rps1 == pytest.approx(5.0) and rps2 == pytest.approx(0.0)
    assert sum(h.rps for h in state.holds.values()) == pytest.approx(5.0)


def test_a_renewal_replaces_its_hold_and_release_removes_it() -> None:
    pol = policy(10.0)
    _, _, state = gcra.reserve(EMPTY, SYNC, "turn-1", 4.0, NOW, pol)
    rps, until, state = gcra.reserve(state, SYNC, "turn-1", 6.0, NOW + 1, pol)
    assert rps == 6.0 and until == NOW + 1 + pol.lease_s
    assert list(state.holds) == ["turn-1"] and state.holds["turn-1"].rps == 6.0
    released = gcra.release(state, "turn-1", NOW + 2, pol)
    assert released is not None and not released.holds
    assert gcra.release(released, "turn-1", NOW + 2, pol) is None


def test_an_expired_hold_leaves_room() -> None:
    pol = policy(10.0, fair_share=False)
    state = replace(EMPTY, holds={"gone": Hold("sync", 10.0, NOW - 0.1)})
    rps, _, new = gcra.reserve(state, SYNC, "turn-1", 8.0, NOW, pol)
    assert rps == 8.0 and "gone" not in new.holds


def test_the_holder_past_the_bound_gets_nothing() -> None:
    pol = policy(10_000.0, fair_share=False)
    state = EMPTY
    for i in range(gcra.MAX_HOLDS):
        rps, _, state = gcra.reserve(state, SYNC, f"turn-{i}", 1.0, NOW, pol)
        assert rps == 1.0
    rps, _, state = gcra.reserve(state, SYNC, "one-more", 1.0, NOW, pol)
    assert rps == 0.0 and len(state.holds) == gcra.MAX_HOLDS


# -- bounds ----------------------------------------------------------------------------------


def test_shares_stay_bounded_and_idle_ones_leave() -> None:
    pol = policy(10_000.0)
    state = EMPTY
    for i in range(gcra.MAX_SHARES + 10):
        nxt = admitted(state, Caller(f"live:{i}", "live", 1.0), NOW + i * 0.001, pol)
        assert nxt is not None
        state = nxt
    assert len(state.shares) == gcra.MAX_SHARES
    assert "live:0" not in state.shares and f"live:{gcra.MAX_SHARES + 9}" in state.shares
    later = NOW + 2 * pol.lease_s + 1
    state = admitted(state, LIVE_A, later, pol)
    assert state is not None and list(state.shares) == ["live:a"]


def test_a_release_and_an_observation_drop_idle_shares_too() -> None:
    # Every write drops a principal idle for two leases, whichever call makes it, so the
    # row stays within the principals that draw.
    pol = policy(10.0)
    _, _, state = gcra.reserve(EMPTY, SYNC, "turn-1", 1.0, NOW, pol)
    state = replace(state, shares={**state.shares, "live:a": Share(1.0, "live", NOW, NOW)})
    later = NOW + 2 * pol.lease_s + 1
    released = gcra.release(state, "turn-1", later, pol)
    assert released is not None and not released.shares and not released.holds
    observed = gcra.observe(state, THROTTLED, later, pol)
    assert observed is not None and not observed.shares and not observed.holds
    # Within two leases they stay.
    kept = gcra.observe(state, THROTTLED, NOW + 1, pol)
    assert kept is not None and set(kept.shares) == {"sync", "live:a"}


# -- the replay check ------------------------------------------------------------------------


def _within_bound(times: list[float], rate: float, burst: float) -> bool:
    times = sorted(times)
    for length in (1.0, 10.0, 60.0):
        j = 0
        for i, start in enumerate(times):
            while j < len(times) and times[j] < start + length:
                j += 1
            if j - i > rate * length + burst:
                return False
    return True


def test_replay_never_exceeds_rate() -> None:
    rate = 10.0
    pol = policy(rate)
    callers = [Caller(f"live:{i}", "live", 1.0) for i in range(3)] + [SYNC]
    for seed in range(200):
        rng = random.Random(seed)
        arrivals = sorted(
            (NOW + rng.uniform(0, 60.0), rng.randrange(len(callers)))
            for _ in range(int(3 * rate * 60))
        )
        state, admitted_at = EMPTY, []
        for t, who in arrivals:
            verdict = gcra.decide(state, callers[who], 1, t, pol)
            if isinstance(verdict, Admit):
                state = verdict.state
                admitted_at.append(t)
            elif verdict.state is not None:
                state = verdict.state
        assert _within_bound(admitted_at, rate, max(1.0, rate)), seed


# -- learning --------------------------------------------------------------------------------

THROTTLED = Observation(True, None, None, None, None)


def test_two_throttles_within_a_second_halve_once_down_to_the_floor() -> None:
    pol = policy(10.0)
    state = gcra.observe(EMPTY, THROTTLED, NOW, pol)
    assert state is not None and state.learned_rps == 5.0
    again = gcra.observe(state, THROTTLED, NOW + 0.5, pol)
    assert again is not None and again.learned_rps == 5.0  # counted, not halved
    assert gcra.throttled_24h(again, NOW + 0.5) == 2
    for i in range(10):
        again = gcra.observe(again, THROTTLED, NOW + 2 + i * 2, pol)
        assert again is not None
    assert again.learned_rps == pytest.approx(0.5)  # 5% of the cap


def test_a_throttle_halves_the_rate_in_force_under_a_lowered_cap() -> None:
    # Learned 8 at a declared 10, then the headers say 4: the rate is 4, and a throttle
    # halves that, not the stored 8.
    pol = policy(10.0)
    state = replace(EMPTY, learned_rps=8.0, header_rps=4.0)
    halved = gcra.observe(state, THROTTLED, NOW, pol)
    assert halved is not None and halved.learned_rps == 2.0
    assert gcra.rate(halved, pol) == 2.0
    # The same when the declared limit drops below the learned rate.
    lowered = gcra.observe(replace(EMPTY, learned_rps=8.0), THROTTLED, NOW, policy(3.0))
    assert lowered is not None and lowered.learned_rps == 1.5


def test_reservations_alone_step_the_learned_rate_back() -> None:
    # A budget only remote holders draw: after a throttle, each clean window's renewal
    # adds one step, as a grant would.
    pol = policy(10.0)
    state = gcra.observe(EMPTY, THROTTLED, NOW, pol)
    assert state is not None and state.learned_rps == 5.0
    renewed = NOW
    while renewed < NOW + gcra.AIMD_WINDOW_S:
        renewed += pol.lease_s / 2
        _, _, state = gcra.reserve(state, SYNC, "turn-1", 1.0, renewed, pol)
    assert state.learned_rps == 6.0 and state.clean_since == renewed
    _, _, paused = gcra.reserve(
        replace(state, paused_until=renewed + 2 * gcra.AIMD_WINDOW_S),
        SYNC,
        "turn-1",
        1.0,
        renewed + gcra.AIMD_WINDOW_S,
        pol,
    )
    assert paused.learned_rps == 6.0  # no step during a pause


def test_each_clean_window_adds_one_step_until_the_cap() -> None:
    pol = policy(10.0, burst=100.0)
    state = replace(EMPTY, learned_rps=7.0, clean_since=NOW)
    step = admitted(state, LIVE_A, NOW + 30, pol)
    assert step is not None and step.learned_rps == 7.0
    step = admitted(step, LIVE_A, NOW + gcra.AIMD_WINDOW_S, pol)
    assert step is not None and step.learned_rps == 8.0  # max(1, 5% of 10)
    step = admitted(step, LIVE_A, NOW + 2 * gcra.AIMD_WINDOW_S, pol)
    step = admitted(step, LIVE_A, NOW + 3 * gcra.AIMD_WINDOW_S, pol) if step else None
    assert step is not None and step.learned_rps is None  # back at the cap


def test_the_throttle_count_keeps_24_hours() -> None:
    pol = policy(10.0)
    state = gcra.observe(EMPTY, THROTTLED, NOW, pol)
    assert state is not None
    later = gcra.observe(state, THROTTLED, NOW + 25 * 3600, pol)
    assert later is not None and gcra.throttled_24h(later, NOW + 25 * 3600) == 1
    assert len(later.throttled) == 1


def _observed(status: int, headers: dict[str, str], now: float = NOW) -> gcra.State | None:
    return gcra.observe(EMPTY, gcra.parse_headers(status, headers, now=now), now, policy(10.0))


def test_retry_after_pauses_the_budget() -> None:
    state = _observed(429, {"Retry-After": "120"})
    assert state is not None and state.paused_until == NOW + 120


def test_retry_after_as_a_date_reads_against_the_answers_date() -> None:
    headers = {
        "retry-after": "Wed, 21 Oct 2015 07:28:30 GMT",
        "DATE": "Wed, 21 Oct 2015 07:28:00 GMT",
    }
    assert gcra.parse_headers(429, headers, now=NOW).retry_after_s == 30.0
    past = {"Retry-After": "Wed, 21 Oct 2015 07:28:00 GMT"}
    assert gcra.parse_headers(429, past, now=NOW).retry_after_s == 0.0


# A year or a zone offset too large for a datetime: the date parser raises OverflowError.
_OUT_OF_RANGE_DATES = (
    "Mon, 01 Jan 99999999999 00:00:00 GMT",
    "Mon, 01 Jan 2026 00:00:00 +999999999999999999",
)


@pytest.mark.parametrize("date", _OUT_OF_RANGE_DATES)
def test_an_out_of_range_retry_after_date_is_listed_unparsed(date: str) -> None:
    obs = gcra.parse_headers(429, {"Retry-After": date}, now=NOW)
    assert obs.retry_after_s is None and obs.unparsed == ("retry-after",)


@pytest.mark.parametrize("date", _OUT_OF_RANGE_DATES)
def test_an_out_of_range_answer_date_falls_back_to_now(date: str) -> None:
    headers = {"Retry-After": "Tue, 14 Nov 2023 22:14:00 GMT", "Date": date}  # NOW + 40 s
    obs = gcra.parse_headers(429, headers, now=NOW)
    assert obs.retry_after_s == 40.0 and not obs.unparsed


def test_a_pause_is_capped_at_an_hour() -> None:
    state = _observed(429, {"Retry-After": "7200"})
    assert state is not None and state.paused_until == NOW + gcra.MAX_PAUSE_S


def test_x_ratelimit_reset_is_epoch_seconds_above_a_billion_else_a_delta() -> None:
    epoch = gcra.parse_headers(200, {"X-RateLimit-Reset": "1700000030"}, now=NOW)
    assert epoch.reset_s == 30.0
    delta = gcra.parse_headers(200, {"X-RateLimit-Reset": "30"}, now=NOW)
    assert delta.reset_s == 30.0
    both = {"X-RateLimit-Remaining": "0", "X-RateLimit-Reset": "1700000030"}
    state = _observed(200, both)
    assert state is not None and state.paused_until == NOW + 30


@pytest.mark.parametrize(
    "headers,rps",
    [
        ({"RateLimit-Policy": "10;w=1"}, 10.0),
        ({"RateLimit-Policy": "100;w=60"}, 100 / 60),
        ({"RateLimit-Policy": '"burst";q=100;w=10, "day";q=1000;w=86400'}, 10.0),
        ({"X-RateLimit-Limit": "600", "X-RateLimit-Window": "60"}, 10.0),
        ({"X-RateLimit-Limit": "600", "RateLimit-Policy": '"p";w=60'}, 10.0),
        ({"X-RateLimit-Limit": "600"}, None),  # a limit without a window sets no rate
    ],
)
def test_header_limits(headers: dict[str, str], rps: float | None) -> None:
    obs = gcra.parse_headers(200, headers, now=NOW)
    assert obs.limit_rps == (pytest.approx(rps) if rps is not None else None)
    state = gcra.observe(EMPTY, obs, NOW, policy(1000.0))
    assert (state.header_rps if state else None) == obs.limit_rps


@pytest.mark.parametrize(
    "headers",
    [
        {"RateLimit": "r=0, t=12"},
        {"RateLimit": '"default";r=0;t=12'},
        {"RateLimit-Remaining": "0", "RateLimit-Reset": "12"},
    ],
)
def test_no_calls_remaining_pauses_until_the_reset(headers: dict[str, str]) -> None:
    state = _observed(200, headers)
    assert state is not None and state.paused_until == NOW + 12


def test_garbage_is_listed_unparsed_and_changes_nothing() -> None:
    obs = gcra.parse_headers(
        429,
        {"Retry-After": "soon", "RateLimit-Policy": "x" * 65, "X-RateLimit-Remaining": "-1"},
        now=NOW,
    )
    assert obs.retry_after_s is None and obs.limit_rps is None and obs.remaining is None
    assert set(obs.unparsed) == {"retry-after", "ratelimit-policy", "x-ratelimit-remaining"}
    state = gcra.observe(EMPTY, obs, NOW, policy(10.0))
    assert state is not None and state.paused_until == EMPTY.paused_until  # a throttle only


def test_retry_after_on_a_success_is_ignored() -> None:
    obs = gcra.parse_headers(200, {"Retry-After": "30"}, now=NOW)
    assert obs.empty and not obs.throttled
    assert gcra.observe(EMPTY, obs, NOW, policy(10.0)) is None


def test_a_503_throttles_only_with_retry_after() -> None:
    assert gcra.parse_headers(503, {"Retry-After": "5"}, now=NOW).throttled
    assert not gcra.parse_headers(503, {}, now=NOW).throttled


# -- the state's JSON ------------------------------------------------------------------------


def test_to_json_and_back() -> None:
    state = gcra.State(
        fencing_token=7,
        tat=NOW + 1,
        declared_rps=10.0,
        header_rps=4.0,
        learned_rps=2.0,
        clean_since=NOW - 3,
        last_decrease=NOW - 4,
        paused_until=-math.inf,
        shares={"live:a": Share(1.0, "live", NOW, NOW + 0.5)},
        holds={"turn-1": Hold("sync", 1.5, NOW + 5)},
        throttled=((int(NOW // 3600), 3),),
    )
    body = gcra.to_json(state)
    assert body["paused_until"] is None
    assert gcra.from_json(7, body) == state
    assert gcra.from_json(0, gcra.to_json(EMPTY)) == EMPTY


@pytest.mark.parametrize(
    "field,value",
    [
        ("tat", "soon"),
        ("learned_rps", -1),
        ("declared_rps", True),
        ("paused_until", [1]),
        ("shares", ["live:a"]),
        ("holds", "turn-1"),
        ("throttled", {"1": 2}),
    ],
)
def test_a_field_of_the_wrong_type_reads_as_unset(field: str, value: object) -> None:
    body = gcra.to_json(replace(EMPTY, tat=NOW, learned_rps=2.0))
    body[field] = value
    state = gcra.from_json(3, body | {"from_a_later_build": 1})
    assert getattr(state, field) == getattr(EMPTY, field)
    assert state.fencing_token == 3
    assert gcra.from_json(3, "not json") == replace(EMPTY, fencing_token=3)
