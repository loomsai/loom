"""An in-memory upstream budget store with a settable clock, behind the store protocol of
`server.core.upstream_budget`:

    budgets = install(monkeypatch)
    grant = await upstream_budget.acquire(KEY, 1, "live", principal="live:a")
    budgets.advance(0.5)
    assert budgets.grants(KEY) == 1 and budgets.share(KEY, "live:a").cls == "live"

Every write is a compare-and-set on the fencing token, as the stores' are. `down` makes
every call raise, `conflicts` makes the next writes report a conflict, and `log` keeps each
write that landed: the key, the state before and after, and whether it was durable.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace

import pytest

from server.core import gcra, upstream_budget
from server.core.upstream_budget import BudgetKey


class FakeBudgets:
    name = "memory"

    def __init__(self, now: float = 1_000_000.0) -> None:
        self.now = now
        self.down = False
        self.conflicts = 0
        self.log: list[tuple[BudgetKey, gcra.State, gcra.State, bool]] = []
        self.rows: dict[BudgetKey, gcra.State] = {}

    def _check(self) -> None:
        if self.down:
            raise ConnectionError("the fake budget store is down")

    async def read(self, key: BudgetKey) -> tuple[gcra.State, float]:
        self._check()
        return self.rows.get(key, gcra.EMPTY), self.now

    async def write(
        self, key: BudgetKey, read: gcra.State, new: gcra.State, *, durable: bool
    ) -> bool:
        self._check()
        if self.conflicts > 0:
            self.conflicts -= 1
            return False
        if self.rows.get(key, gcra.EMPTY).fencing_token != read.fencing_token:
            return False
        before = self.rows.get(key, gcra.EMPTY)
        self.rows[key] = replace(new, fencing_token=read.fencing_token + 1)
        self.log.append((key, before, self.rows[key], durable))
        return True

    async def scan(
        self, org: str, keys: Sequence[BudgetKey]
    ) -> list[tuple[BudgetKey, gcra.State, float]]:
        self._check()
        return [(key, self.rows[key], self.now) for key in keys if key in self.rows]

    def advance(self, seconds: float) -> None:
        self.now += seconds

    def state(self, key: BudgetKey) -> gcra.State:
        return self.rows.get(key, gcra.EMPTY)

    def paused(self, key: BudgetKey) -> float | None:
        """Seconds the budget stays paused, or None."""
        left = self.state(key).paused_until - self.now
        return left if left > 0 else None

    def grants(self, key: BudgetKey) -> int:
        """The writes of `key` that moved its virtual time: one per grant."""
        return sum(1 for k, before, after, _ in self.log if k == key and after.tat != before.tat)

    def shares(self, key: BudgetKey) -> Mapping[str, gcra.Share]:
        """The budget's shares, each under its principal's `upstream_budget.share_key`."""
        return self.state(key).shares

    def share(self, key: BudgetKey, principal: str) -> gcra.Share:
        return self.shares(key)[upstream_budget.share_key(principal)]

    def holds(self, key: BudgetKey) -> Mapping[str, gcra.Hold]:
        return self.state(key).holds


def install(monkeypatch: pytest.MonkeyPatch, fake: FakeBudgets | None = None) -> FakeBudgets:
    """Bind `upstream_budget._store` to `fake` (a new one by default) and answer it."""
    budgets = fake or FakeBudgets()
    monkeypatch.setattr(upstream_budget, "_store", lambda: budgets)
    return budgets
