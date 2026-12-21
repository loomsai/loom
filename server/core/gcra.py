"""The upstream budget's decision, with no I/O: a GCRA over the budget's rate, weighted fair
shares between the principals that draw on it, the reservations of remote holders, and the
rate learned from the upstream's answers (docs/architecture/upstream-budgets.md).

Every time is epoch seconds on the store's clock, read with the budget's state:
`server.core.upstream_budget` reads a budget, decides here and writes the new state by a
compare-and-set, so no decision depends on a process's own clock. A refusal never moves the
budget's virtual time; it returns at most the caller's seen mark.
"""

from __future__ import annotations

import email.utils
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC
from typing import Any, Literal, get_args

PrincipalClass = Literal["live", "sync"]
PRINCIPAL_CLASSES: tuple[PrincipalClass, ...] = get_args(PrincipalClass)
DenyReason = Literal["paused", "rate_limited", "contended"]

MAX_SHARES = 64  # not a setting: bounds the row; idle shares leave first
MAX_HOLDS = 64  # not a setting: bounds the row; a reserve past it grants 0
AIMD_WINDOW_S = 60.0  # not a setting: the clean window before one additive step
MAX_PAUSE_S = 3600.0  # not a setting: the longest pause one upstream answer can set
MIN_WAIT_S = 0.005  # not a setting: the shortest retry a refusal names
DECREASE_GAP_S = 1.0  # not a setting: at most one halving a second
FLOOR_SHARE = 0.05  # not a setting: the learned rate never drops below 5% of the cap
STEP_SHARE = 0.05  # not a setting: an additive step is max(1, 5% of the cap)
# not a setting: the float resolution of an epoch time, so an exact fit is not refused
CLOCK_EPS_S = 1e-6
# not a setting: a longer header value is no rate-limit field, and is listed as unparsed
HEADER_VALUE_MAX = 64
# not a setting: an X-RateLimit-Reset above this is an epoch time, below it a delta
EPOCH_RESET_MIN = 1e9

_NUMBER = re.compile(r"\d+(?:\.\d+)?")


@dataclass(frozen=True, slots=True)
class Share:
    """One principal's place in the fair share."""

    weight: float
    cls: PrincipalClass
    seen: float  # its last draw, refusal or reservation
    tat: float  # its virtual time at its fair-share rate


@dataclass(frozen=True, slots=True)
class Hold:
    """One remote holder's reservation (a worker turn), keyed by holder id."""

    principal: str
    rps: float
    until: float


@dataclass(frozen=True, slots=True)
class State:
    fencing_token: int
    tat: float
    declared_rps: float | None
    header_rps: float | None
    learned_rps: float | None  # None: at the cap
    clean_since: float
    last_decrease: float
    paused_until: float
    shares: Mapping[str, Share]
    holds: Mapping[str, Hold]
    throttled: tuple[tuple[int, int], ...]  # (epoch hour, throttled answers)


EMPTY = State(0, -math.inf, None, None, None, -math.inf, -math.inf, -math.inf, {}, {}, ())


@dataclass(frozen=True, slots=True)
class Policy:
    """The settings and the caller's declared limit, read for each call."""

    unknown_rps: float
    lease_s: float
    fair_share: bool
    declared_rps: float | None
    burst: float | None


@dataclass(frozen=True, slots=True)
class Caller:
    principal: str
    cls: PrincipalClass
    weight: float


@dataclass(frozen=True, slots=True)
class Observation:
    """What one upstream answer says about its limit."""

    throttled: bool  # 429, or 503 with Retry-After
    retry_after_s: float | None
    limit_rps: float | None  # RateLimit-Policy q/w, or X-RateLimit-Limit over a stated window
    remaining: int | None
    reset_s: float | None
    unparsed: tuple[str, ...] = ()  # header names present but unreadable

    @property
    def empty(self) -> bool:
        """Nothing in it can change a budget's state."""
        return (
            not self.throttled
            and self.limit_rps is None
            and not (self.remaining == 0 and (self.reset_s or 0.0) > 0)
        )


@dataclass(frozen=True, slots=True)
class Admit:
    tokens: int
    state: State


@dataclass(frozen=True, slots=True)
class Refuse:
    retry_after_s: float
    reason: DenyReason
    state: State | None  # None: nothing to write; otherwise only the caller's seen mark


def cap(state: State, policy: Policy) -> float:
    """The lowest known limit, declared or from the upstream's headers, else the rate of a
    budget whose limit is unknown."""
    known = [x for x in (policy.declared_rps, state.header_rps) if x is not None and x > 0]
    return min(known) if known else policy.unknown_rps


def rate(state: State, policy: Policy) -> float:
    c = cap(state, policy)
    return c if state.learned_rps is None else min(c, state.learned_rps)


def _live(holds: Mapping[str, Hold], now: float) -> dict[str, Hold]:
    return {k: h for k, h in holds.items() if h.until > now}


def _held_by(holds: Mapping[str, Hold], principal: str) -> float:
    return sum(h.rps for h in holds.values() if h.principal == principal)


def _active(
    state: State, holds: Mapping[str, Hold], caller: Caller, now: float, policy: Policy
) -> dict[str, float]:
    """Each active principal's weight: shares seen within two leases, the principals of
    live holds, and the caller at its own weight."""
    horizon = 2 * policy.lease_s
    active = {p: s.weight for p, s in state.shares.items() if now - s.seen <= horizon}
    for h in holds.values():
        if h.principal not in active:
            share = state.shares.get(h.principal)
            active[h.principal] = share.weight if share else 1.0
    active[caller.principal] = caller.weight
    return active


def _kept_shares(
    shares: Mapping[str, Share], holds: Mapping[str, Hold], now: float, policy: Policy
) -> dict[str, Share]:
    """`shares` less those idle for two leases whose principal holds no live reservation:
    every write drops them, so a principal leaves the row at the key's next write."""
    horizon = 2 * policy.lease_s
    holding = {h.principal for h in holds.values()}
    return {p: s for p, s in shares.items() if now - s.seen <= horizon or p in holding}


def _put_share(
    shares: Mapping[str, Share],
    holds: Mapping[str, Hold],
    principal: str,
    share: Share,
    now: float,
    policy: Policy,
) -> dict[str, Share]:
    """`shares` with `principal`'s replaced, less the idle ones, and past `MAX_SHARES` less
    the least recently seen."""
    kept = _kept_shares(shares, holds, now, policy)
    kept.pop(principal, None)
    if len(kept) >= MAX_SHARES:
        for p in sorted(kept, key=lambda p: kept[p].seen)[: len(kept) - MAX_SHARES + 1]:
            del kept[p]
    kept[principal] = share
    return kept


def _seen(state: State, caller: Caller, now: float, policy: Policy) -> State | None:
    """The caller's seen mark, so a waiting principal counts as active: written only when
    it has no share yet or its mark is older than half a lease."""
    me = state.shares.get(caller.principal)
    if me is not None and now - me.seen < policy.lease_s / 2:
        return None
    share = Share(caller.weight, caller.cls, now, me.tat if me else now)
    holds = _live(state.holds, now)
    shares = _put_share(state.shares, holds, caller.principal, share, now, policy)
    return replace(state, holds=holds, shares=shares)


def _additive_step(state: State, now: float, policy: Policy) -> State:
    """One additive step of the learned rate after a clean window, taken by a grant or a
    reservation; back at the cap it is None again."""
    if state.learned_rps is None or now - state.clean_since < AIMD_WINDOW_S:
        return state
    c = cap(state, policy)
    learned = state.learned_rps + max(1.0, STEP_SHARE * c)
    return replace(state, learned_rps=None if learned >= c else learned, clean_since=now)


def decide(state: State, caller: Caller, n: int, now: float, policy: Policy) -> Admit | Refuse:
    """Admit `n` calls now, or refuse with the wait until they would be admitted.

    The budget's rate less the live holds is drawn by one GCRA. With the fair share on and
    two principals or more active, a caller past its weighted share is held to half the
    burst headroom beyond its own calls, so it takes only what the principals within their
    shares leave."""
    if now < state.paused_until:
        return Refuse(state.paused_until - now, "paused", _seen(state, caller, now, policy))
    r = rate(state, policy)
    holds = _live(state.holds, now)
    ra = r - sum(h.rps for h in holds.values())
    if ra <= 0:
        first_end = min((h.until for h in holds.values()), default=now)
        return Refuse(
            max(MIN_WAIT_S, first_end - now), "rate_limited", _seen(state, caller, now, policy)
        )
    t = 1.0 / ra
    b = max(policy.burst or max(1.0, r), float(n))
    me = state.shares.get(caller.principal)
    p_tat = max(me.tat, now) if me else now
    level, s_p = 1.0, 0.0
    if policy.fair_share:
        active = _active(state, holds, caller, now, policy)
        if len(active) >= 2:
            s_p = r * caller.weight / sum(active.values()) - _held_by(holds, caller.principal)
            if s_p <= 0 or p_tat + n / s_p - now > max(1.0, s_p) / s_p + CLOCK_EPS_S:
                level = 0.5
    new_tat = max(state.tat, now) + n * t
    if new_tat - now <= (n + level * (b - n)) * t + CLOCK_EPS_S:
        share = Share(caller.weight, caller.cls, now, p_tat + (n / s_p if s_p > 0 else 0.0))
        new = replace(
            state,
            tat=new_tat,
            declared_rps=policy.declared_rps,
            holds=holds,
            shares=_put_share(state.shares, holds, caller.principal, share, now, policy),
        )
        return Admit(n, _additive_step(new, now, policy))
    t_full = state.tat + n * t - b * t  # when the test passes at level 1
    if level == 1.0:
        at = t_full
    else:
        t_half = state.tat - 0.5 * (b - n) * t  # when it passes at level 1/2
        t_share = p_tat + n / s_p - max(1.0, s_p) / s_p if s_p > 0 else math.inf
        at = min(t_half, max(t_share, t_full))
    return Refuse(max(MIN_WAIT_S, at - now), "rate_limited", _seen(state, caller, now, policy))


def reserve(
    state: State, caller: Caller, holder: str, want_rps: float, now: float, policy: Policy
) -> tuple[float, float, State]:
    """A remote holder's reservation: up to `want_rps` of the rate the other holds leave,
    within the caller's weighted share while another principal is active. Its calls are
    paced by the holder, not drawn here. A renewal by the same holder replaces its hold;
    during a pause, or past `MAX_HOLDS` holders, it grants 0. Outside a pause it steps the
    learned rate as a grant does, so a budget only holders draw recovers from a throttle.
    Answers (rps, until, state)."""
    holds = {k: h for k, h in _live(state.holds, now).items() if k != holder}
    me = state.shares.get(caller.principal)
    share = Share(caller.weight, caller.cls, now, me.tat if me else now)
    shares = _put_share(state.shares, holds, caller.principal, share, now, policy)
    if now < state.paused_until:
        return 0.0, state.paused_until, replace(state, holds=holds, shares=shares)
    state = _additive_step(state, now, policy)
    if len(holds) >= MAX_HOLDS:
        return 0.0, now + policy.lease_s, replace(state, holds=holds, shares=shares)
    r = rate(state, policy)
    room = r - sum(h.rps for h in holds.values())
    if policy.fair_share:
        active = _active(state, holds, caller, now, policy)
        if len(active) >= 2:
            fair = r * caller.weight / sum(active.values()) - _held_by(holds, caller.principal)
            room = min(room, fair)
    rps = max(0.0, min(want_rps, room))
    until = now + policy.lease_s
    holds[holder] = Hold(caller.principal, rps, until)  # a 0 hold still marks it active
    new = replace(state, declared_rps=policy.declared_rps, holds=holds, shares=shares)
    return rps, until, new


def release(state: State, holder: str, now: float, policy: Policy) -> State | None:
    """The state without `holder`'s hold; None when it holds none."""
    if holder not in state.holds:
        return None
    holds = {k: h for k, h in _live(state.holds, now).items() if k != holder}
    return replace(state, holds=holds, shares=_kept_shares(state.shares, holds, now, policy))


def observe(state: State, obs: Observation, now: float, policy: Policy) -> State | None:
    """What an upstream answer teaches the budget; None when it changes nothing.

    A limit in the headers sets `header_rps`. A throttle counts toward the last 24 hours,
    restarts the clean window and halves the rate, at most once a second and never below
    `FLOOR_SHARE` of the cap; its Retry-After pauses the budget. No calls remaining pauses
    it until the reset."""
    new = state
    if obs.limit_rps is not None and obs.limit_rps > 0 and obs.limit_rps != state.header_rps:
        new = replace(new, header_rps=obs.limit_rps)
    if obs.throttled:
        hour = int(now // 3600)
        counts = {h: c for h, c in new.throttled if h > hour - 24}
        counts[hour] = counts.get(hour, 0) + 1
        new = replace(new, throttled=tuple(sorted(counts.items())), clean_since=now)
        if now - new.last_decrease >= DECREASE_GAP_S:
            c = cap(new, policy)
            learned = max(rate(new, policy) / 2, FLOOR_SHARE * c)
            new = replace(new, learned_rps=learned, last_decrease=now)
        if obs.retry_after_s is not None:
            until = now + min(obs.retry_after_s, MAX_PAUSE_S)
            new = replace(new, paused_until=max(new.paused_until, until))
    if obs.remaining == 0 and obs.reset_s is not None and obs.reset_s > 0:
        until = now + min(obs.reset_s, MAX_PAUSE_S)
        new = replace(new, paused_until=max(new.paused_until, until))
    if new == state:
        return None
    holds = _live(new.holds, now)
    return replace(new, holds=holds, shares=_kept_shares(new.shares, holds, now, policy))


def _number(value: str | None) -> float | None:
    """A non-negative decimal, or None."""
    return float(value) if value is not None and _NUMBER.fullmatch(value) else None


def _count(value: str | None) -> int | None:
    """A non-negative integer, or None."""
    return int(value) if value is not None and value.isascii() and value.isdigit() else None


def _http_date(value: str) -> float | None:
    """An HTTP date as epoch seconds, or None. A year or a zone offset too large for a
    datetime raises OverflowError, which reads as unparsed too."""
    try:
        when = email.utils.parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None
    if when.tzinfo is None:  # "-0000": UTC with no stated zone
        when = when.replace(tzinfo=UTC)
    return when.timestamp()


def _fields(value: str) -> tuple[str, dict[str, str]]:
    """A structured header's first member and every `key=value` parameter in it, across
    `;` and `,`, the first of each key kept."""
    parts = [p.strip() for p in re.split(r"[;,]", value)]
    params: dict[str, str] = {}
    for part in parts:
        key, sep, val = part.partition("=")
        if sep:
            params.setdefault(key.strip().lower(), val.strip().strip('"'))
    return parts[0], params


class _Headers:
    """One answer's headers by lower-case name, and the names whose value was unreadable."""

    def __init__(self, headers: Mapping[str, str]) -> None:
        self.h = {str(k).strip().lower(): str(v).strip() for k, v in headers.items()}
        self.unparsed: list[str] = []

    def value(self, name: str) -> str | None:
        v = self.h.get(name)
        if v is None:
            return None
        if not v or len(v) > HEADER_VALUE_MAX or not v.isprintable():
            self.unparsed.append(name)
            return None
        return v

    def bad(self, name: str) -> None:
        self.unparsed.append(name)


def _retry_after(h: _Headers, now: float) -> float | None:
    """Retry-After in seconds: a count, or an HTTP date less the answer's Date."""
    if (v := h.value("retry-after")) is None:
        return None
    if (seconds := _count(v)) is not None:
        return float(seconds)
    if (when := _http_date(v)) is not None:
        told = _http_date(h.h["date"]) if "date" in h.h else None
        return max(0.0, when - (told if told is not None else now))
    h.bad("retry-after")
    return None


def _policy(h: _Headers) -> tuple[float | None, float | None]:
    """RateLimit-Policy's rate and window: `q` (or the older bare quota) over `w`."""
    if (v := h.value("ratelimit-policy")) is None:
        return None, None
    head, params = _fields(v)
    quota = _number(head)
    if quota is None:
        quota = _number(params.get("q"))
    window = _number(params.get("w"))
    if window is not None and window <= 0:
        window = None
    if quota is None or window is None:
        h.bad("ratelimit-policy")
        return None, window
    return quota / window, window


def _remaining(h: _Headers, now: float) -> tuple[int | None, float | None]:
    """The calls remaining and the seconds to the reset: RateLimit `r` and `t` first,
    then the older RateLimit-Remaining and -Reset, then X-RateLimit-*, whose reset past
    `EPOCH_RESET_MIN` is epoch seconds."""
    remaining: int | None = None
    reset_s: float | None = None
    if (v := h.value("ratelimit")) is not None:
        _, params = _fields(v)
        r = params.get("r", params.get("remaining"))
        t = params.get("t", params.get("reset"))
        remaining, reset_s = _count(r), _number(t)
        if (
            (r is None and t is None)
            or (r is not None and remaining is None)
            or (t is not None and reset_s is None)
        ):
            h.bad("ratelimit")
    for name in ("ratelimit-remaining", "x-ratelimit-remaining"):
        if (v := h.value(name)) is not None:
            if (got := _count(v)) is None:
                h.bad(name)
            elif remaining is None:
                remaining = got
    for name in ("ratelimit-reset", "x-ratelimit-reset"):
        if (v := h.value(name)) is not None:
            if (at := _number(v)) is None:
                h.bad(name)
            elif reset_s is None:
                epoch = name.startswith("x-") and at > EPOCH_RESET_MIN
                reset_s = max(0.0, at - now) if epoch else at
    return remaining, reset_s


def _x_limit(h: _Headers, window: float | None) -> float | None:
    """X-RateLimit-Limit over the policy's window, else over X-RateLimit-Window."""
    x_window: float | None = None
    if (v := h.value("x-ratelimit-window")) is not None:
        x_window = _number(v)
        if x_window is None or x_window <= 0:
            h.bad("x-ratelimit-window")
            x_window = None
    if (v := h.value("x-ratelimit-limit")) is None:
        return None
    limit = _number(v)
    if limit is None:
        h.bad("x-ratelimit-limit")
        return None
    over = window or x_window
    return None if over is None else limit / over


def parse_headers(status: int, headers: Mapping[str, str], *, now: float) -> Observation:
    """The rate-limit fields of one answer: Retry-After (seconds, or an HTTP date read
    against the answer's Date), the RateLimit-Policy and RateLimit fields of the IETF draft
    and its older forms, and the X-RateLimit-* convention. Names are matched in any case; a
    value that is empty, longer than `HEADER_VALUE_MAX` or unreadable is left out and its
    header named in `unparsed`."""
    h = _Headers(headers)
    retry_after = _retry_after(h, now)
    limit_rps, window = _policy(h)
    remaining, reset_s = _remaining(h, now)
    x_limit = _x_limit(h, window)
    if limit_rps is None:
        limit_rps = x_limit
    throttled = status == 429 or (status == 503 and "retry-after" in h.h)
    return Observation(throttled, retry_after, limit_rps, remaining, reset_s, tuple(h.unparsed))


def throttled_24h(state: State, now: float) -> int:
    """The throttled answers of the last 24 hours."""
    hour = int(now // 3600)
    return sum(c for h, c in state.throttled if h > hour - 24)


def active_principals(state: State, now: float, lease_s: float) -> int:
    """The principals seen within two leases or holding a live reservation."""
    horizon = 2 * lease_s
    active = {p for p, s in state.shares.items() if now - s.seen <= horizon}
    active |= {h.principal for h in state.holds.values() if h.until > now}
    return len(active)


def _time_out(x: float) -> float | None:
    return x if math.isfinite(x) else None


def to_json(state: State) -> dict[str, Any]:
    """The state as JSON, every time in epoch seconds and None for an unset one."""
    return {
        "tat": _time_out(state.tat),
        "declared_rps": state.declared_rps,
        "header_rps": state.header_rps,
        "learned_rps": state.learned_rps,
        "clean_since": _time_out(state.clean_since),
        "last_decrease": _time_out(state.last_decrease),
        "paused_until": _time_out(state.paused_until),
        "shares": {
            p: {"weight": s.weight, "cls": s.cls, "seen": s.seen, "tat": s.tat}
            for p, s in state.shares.items()
        },
        "holds": {
            k: {"principal": h.principal, "rps": h.rps, "until": h.until}
            for k, h in state.holds.items()
        },
        "throttled": [[h, c] for h, c in state.throttled],
    }


def _finite(v: Any) -> float | None:
    if isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v):
        return None
    return float(v)


def _time_in(v: Any) -> float:
    got = _finite(v)
    return -math.inf if got is None else got


def _positive(v: Any) -> float | None:
    got = _finite(v)
    return got if got is not None and got > 0 else None


def _shares_in(v: Any) -> dict[str, Share]:
    out: dict[str, Share] = {}
    if not isinstance(v, Mapping):
        return out
    for p, s in v.items():
        if (
            not isinstance(p, str)
            or not isinstance(s, Mapping)
            or s.get("cls") not in PRINCIPAL_CLASSES
        ):
            continue
        weight, seen, tat = (
            _positive(s.get("weight")),
            _finite(s.get("seen")),
            _finite(s.get("tat")),
        )
        if weight is not None and seen is not None and tat is not None:
            out[p] = Share(weight, s["cls"], seen, tat)
    return out


def _holds_in(v: Any) -> dict[str, Hold]:
    out: dict[str, Hold] = {}
    if not isinstance(v, Mapping):
        return out
    for k, h in v.items():
        if not isinstance(k, str) or not isinstance(h, Mapping):
            continue
        principal, rps, until = h.get("principal"), _finite(h.get("rps")), _finite(h.get("until"))
        if isinstance(principal, str) and rps is not None and rps >= 0 and until is not None:
            out[k] = Hold(principal, rps, until)
    return out


def _throttled_in(v: Any) -> tuple[tuple[int, int], ...]:
    if not isinstance(v, list):
        return ()
    return tuple(
        (e[0], e[1])
        for e in v
        if isinstance(e, list | tuple)
        and len(e) == 2
        and all(isinstance(x, int) and not isinstance(x, bool) for x in e)
    )


def from_json(token: int, data: Any) -> State:
    """`to_json`'s state back, at `token`. A field of the wrong type reads as `EMPTY`'s, a
    malformed share, hold or count is left out, and an unknown key is ignored: `to_json`
    writes only the keys this build knows, so a key a later build adds reads as unset
    once this build has written the state."""
    if not isinstance(data, Mapping):
        return replace(EMPTY, fencing_token=token)
    return State(
        fencing_token=token,
        tat=_time_in(data.get("tat")),
        declared_rps=_positive(data.get("declared_rps")),
        header_rps=_positive(data.get("header_rps")),
        learned_rps=_positive(data.get("learned_rps")),
        clean_since=_time_in(data.get("clean_since")),
        last_decrease=_time_in(data.get("last_decrease")),
        paused_until=_time_in(data.get("paused_until")),
        shares=_shares_in(data.get("shares")),
        holds=_holds_in(data.get("holds")),
        throttled=_throttled_in(data.get("throttled")),
    )
