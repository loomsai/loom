"""A turn's share of its source's upstream budget, which each reader step waits for.

A step is one call of the reader: a page of its listing, a fetch, or a removal or move
check. A server that serves budget reservations lists `FEATURE` in its claim's
`server_features` and answers the turn's exchanges with the share it may spend: `rps`
upstream calls a second until `ends_in_s` after the answer, and `paused_for_s` when the
upstream asked every caller of the credential to wait. The pacer counts each step as one
call, however many requests it sends the upstream: most send one, and a step that sends
more sends the rest at the reader's own pace
(docs/architecture/upstream-budgets.md#remote-holders). It reads those times on its own
clock when the answer arrives, spaces the reader's steps `1 / rps` apart, never steps
past the share's end without a renewal, and renews at a random point between RENEW_LOW
and RENEW_HIGH of the share, so turns that started together do not renew together. It
asks for WANT_FACTOR times the turn's recent step rate, WANT_FLOOR at least, so a share
follows what the reader uses.

A rate-limit answer of the upstream ends the turn, so no step follows it. The turn's
last commit reports it (`report`): the server teaches the budget before it releases the
share, so every process drawing on the budget, and the next turn's share, waits as the
upstream asked. Only the rate-limit headers in HEADER_NAMES leave the worker, each value
printable ASCII of at most VALUE_MAX characters.

Against a server that answers no budget the pacer is inactive: a step goes at once and
the readers' own pacing is all there is.
"""

from __future__ import annotations

import enum
import math
import random
import re
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from typing import Any, Final

# The word a server lists in `server_features` when it answers a turn's share.
FEATURE: Final = "budget_reservations"
# Renew at this share of the time the reservation has left, drawn at random.
RENEW_LOW, RENEW_HIGH = 0.6, 0.8  # not a setting: spreads the renewals of a fleet
# Ask for this many times the turn's recent step rate, and at least WANT_FLOOR a second.
WANT_FACTOR = 1.2  # not a setting: a share grows while the reader uses all of it
WANT_FLOOR = 1.0  # not a setting: what a claim asks for, before anything was sent
WANT_MAX = 1000.0  # not a setting: the ops' bound on `budget_want_rps`
# The window the recent step rate is measured over, in seconds.
RATE_WINDOW_S = 60.0  # not a setting: a few renewals' worth of steps
# A reservation's length until an answer names one: the server's default.
LEASE_S = 5.0  # not a setting: replaced by the first share answered
# The ops' bounds on the rate-limit answers one exchange carries, and on a header value.
ANSWERS_MAX = 16  # not a setting: the wire bound
VALUE_MAX = 64  # not a setting: the wire bound
# The longest pause a share's `paused_for_s` sets.
PAUSE_MAX_S = 3600.0  # not a setting: the server's bound on a pause
# The rate-limit headers an answer may carry to the server: the ops' allow-list.
HEADER_NAMES: Final = frozenset(
    {
        "retry-after",
        "date",
        "ratelimit",
        "ratelimit-policy",
        "ratelimit-limit",
        "ratelimit-remaining",
        "ratelimit-reset",
        "x-ratelimit-limit",
        "x-ratelimit-remaining",
        "x-ratelimit-reset",
        "x-ratelimit-window",
    }
)
_PRINTABLE = re.compile(r"[\x20-\x7e]*")


@dataclass(frozen=True)
class Observation:
    """One upstream answer as the server is told it: its status and its rate-limit
    headers, already filtered (`observation`)."""

    status: int
    headers: tuple[tuple[str, str], ...]

    def wire(self) -> dict[str, Any]:
        return {"status": self.status, "headers": dict(self.headers)}


def observation(status: int, headers: Mapping[str, str]) -> Observation:
    """`status` and `headers` as the server may be told them: only the names in
    HEADER_NAMES, lowercase, each value printable ASCII of at most VALUE_MAX characters.
    Anything else is dropped here and never sent."""
    kept = {
        name.lower(): value
        for name, value in headers.items()
        if name.lower() in HEADER_NAMES and len(value) <= VALUE_MAX and _PRINTABLE.fullmatch(value)
    }
    return Observation(status if 100 <= status <= 599 else 429, tuple(sorted(kept.items())))


class Step(enum.Enum):
    """What a reader step may do: go, renew the share first, or stop."""

    GO = "go"
    RENEW = "renew"
    SPENT = "spent"


def _seconds(value: Any) -> float | None:
    """A finite number that is not negative, as a float; None for anything else."""
    if type(value) not in (int, float) or not math.isfinite(value) or value < 0:
        return None
    return float(value)


class Pacer:
    """One turn's share. `now` is the clock the turn's deadline is measured on and
    `sleep` waits on it; `rand` draws the point each share is renewed at."""

    def __init__(
        self,
        *,
        now: Callable[[], float],
        sleep: Callable[[float], Awaitable[None]],
        rand: random.Random | None = None,
    ) -> None:
        self._now, self._sleep = now, sleep
        self._rand = rand or random.Random()
        # Whether the server answers a share: set by the claim, and cleared by `off`.
        self.active = False
        # Whether the last share answered runs at a rate a namespace admin declared.
        self.declared = False
        # The length of the last share answered outside a pause.
        self.lease_s = LEASE_S
        # For the turn's log line: the last rate answered, the renewals that answered a
        # share and the seconds steps waited out a pause the server answered.
        self.rps = 0.0
        self.renewals = 0
        self.paused_s = 0.0
        self._ends = self._renew_at = self._paused_until = self._next_at = 0.0
        self._started = now()
        self._steps: deque[float] = deque()
        # The rate-limit answers the next exchange carries: the newest ANSWERS_MAX, the
        # bound of one exchange, which say what the upstream asks now, while an older
        # answer's wait has partly run.
        self._answers: list[dict[str, Any]] = []

    def take(self, answer: Mapping[str, Any], *, features: frozenset[str] | None = None) -> bool:
        """Take the share an answer carries, and say whether it carried one. The claim's
        answer passes its `features`: the pacer is active only when they list FEATURE
        and the claim answered a share. An answer without one leaves the share to run
        out, and the next step renews it."""
        budget = answer.get("budget")
        if features is not None:
            self.active = FEATURE in features and isinstance(budget, dict)
        if not self.active or not isinstance(budget, dict):
            return False
        rps, ends_in = _seconds(budget.get("rps")), _seconds(budget.get("ends_in_s"))
        paused_for = _seconds(budget.get("paused_for_s", 0.0))
        if rps is None or ends_in is None or paused_for is None:
            return False
        now = self._now()
        self.rps, self.declared = rps, budget.get("declared") is True
        self._ends = now + ends_in
        self._renew_at = now + ends_in * self._rand.uniform(RENEW_LOW, RENEW_HIGH)
        if paused_for:
            self._paused_until = max(self._paused_until, now + min(paused_for, PAUSE_MAX_S))
        elif rps > 0 and ends_in > 0:
            self.lease_s = ends_in
        if rps > 0:
            # The next step is due one interval of this rate from now at the latest: the
            # spacing of a slower share before it holds no step back.
            self._next_at = min(self._next_at, now + 1 / rps)
        if features is None:
            self.renewals += 1
        return True

    def off(self) -> None:
        """Pace nothing for the rest of the turn: each step goes at once, and no
        exchange carries a field of the budget."""
        self.active = False

    def want(self) -> float:
        """The rate to ask for: WANT_FACTOR times the steps of the last RATE_WINDOW_S,
        over the part of the window the turn has run, WANT_FLOOR at least."""
        now = self._now()
        while self._steps and self._steps[0] <= now - RATE_WINDOW_S:
            self._steps.popleft()
        span = min(RATE_WINDOW_S, max(now - self._started, 1.0))
        return round(min(WANT_MAX, max(WANT_FLOOR, WANT_FACTOR * len(self._steps) / span)), 3)

    def renewal_due(self) -> bool:
        return self.active and self._now() >= self._renew_at

    def fields(self, *, renewal: bool, answers: bool = True) -> dict[str, Any]:
        """The budget's fields of the next exchange: `budget_want_rps` with `renewal`,
        and with `answers` the rate-limit answers queued since the last exchange, which
        leave the queue. None from an inactive pacer."""
        if not self.active:
            return {}
        fields: dict[str, Any] = {}
        if renewal:
            fields["budget_want_rps"] = self.want()
        if answers and self._answers:
            fields["rate_limit_answers"], self._answers = self._answers, []
        return fields

    def unsent(self, fields: Mapping[str, Any]) -> None:
        """Queue again, before any answer queued since, the rate-limit answers of an
        exchange that was not answered, so the next one carries them."""
        self._answers[:0] = fields.get("rate_limit_answers", [])
        del self._answers[:-ANSWERS_MAX]

    def report(self, seen: Observation) -> None:
        """Queue the upstream's rate-limit answer for the next exchange. It sets no pause:
        the reader's rate limit ends the turn, and the server answers the budget's pause
        to every share after it, the next turn's included."""
        if self.active:
            self._answers.append(seen.wire())
            del self._answers[:-ANSWERS_MAX]

    def hold(self, seconds: float) -> None:
        """No share for `seconds`, then renew: an exchange that answered none."""
        self.rps = 0.0
        self._ends = self._renew_at = self._now() + seconds

    async def step(self, deadline: float) -> Step:
        """Wait until the share allows one more step, and answer GO; RENEW when the share
        ends or is due for renewal first, and SPENT at `deadline`. A share of 0, or one
        whose next step falls past its end, waits for its renewal point: a share slower
        than its own length is then renewed once a point, not again at once."""
        if not self.active:
            return Step.GO
        while True:
            now = self._now()
            if now >= deadline:
                return Step.SPENT
            if now < self._paused_until:
                until = min(self._paused_until, deadline)
                await self._sleep(until - now)
                self.paused_s += until - now
                continue
            if now >= self._renew_at or now >= self._ends:
                return Step.RENEW
            at = max(now, self._next_at) if self.rps > 0 else math.inf
            if at >= self._ends:
                await self._sleep(min(self._renew_at, deadline) - now)
                continue
            if at >= deadline:
                return Step.SPENT
            if at > now:
                await self._sleep(at - now)
            self._next_at = at + 1 / self.rps
            self._steps.append(at)
            return Step.GO
