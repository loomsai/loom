"""The request objectives judged from `loom_telemetry.sli_minute` for `ops.incidents` in the
ClickHouse-only mode, by the thresholds and windows of
deploy/helm/loom/rules/objectives.rules.yaml."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

BurnState = Literal["within", "slow_burn", "fast_burn"]
ObjectiveName = Literal["latency", "server_faults"]

# Times the allowed share that spends 2% of 30 days' error budget in an hour.
FAST_BURN = 14.4
# Times the allowed share that spends 5% of it in 6 hours.
SLOW_BURN = 6.0


@dataclass(frozen=True)
class Calls:
    """The calls an objective counts in a window, and how many of them missed it."""

    total: int
    missed: int

    @property
    def share(self) -> float:
        return self.missed / self.total if self.total else 0.0


@dataclass(frozen=True)
class Objective:
    """The share of calls an objective lets miss over 30 days, and what a burn's long
    window must hold: at least `min_total` calls and `min_missed` misses."""

    name: ObjectiveName
    allowed: float
    min_total: int = 0
    min_missed: int = 0

    def burn(self, hour: Calls) -> float:
        """How many times the allowed share the hour's misses are."""
        return round(hour.share / self.allowed, 2)

    def state(self, m5: Calls, m30: Calls, h1: Calls, h6: Calls) -> BurnState:
        """`fast_burn`, `slow_burn` or `within`, as the chart's rules judge the windows."""

        def burning(long: Calls, short: Calls, rate: float) -> bool:
            limit = rate * self.allowed
            enough = long.total >= self.min_total and long.missed >= self.min_missed
            return enough and long.share > limit and short.share > limit

        if burning(h1, m5, FAST_BURN):
            return "fast_burn"
        if burning(h6, m30, SLOW_BURN):
            return "slow_burn"
        return "within"


# 99% of a class's ok calls within their op's budget; one slow call on a quiet class
# burns nothing.
LATENCY = Objective("latency", allowed=0.01, min_total=20)
# 99.9% of calls without a server fault; one fault on a quiet deployment burns nothing.
SERVER_FAULTS = Objective("server_faults", allowed=0.001, min_missed=5)
