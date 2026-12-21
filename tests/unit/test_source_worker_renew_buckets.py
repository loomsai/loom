"""The renewals of worker turns fit the buckets the worker ops draw on. Turns of one
namespace run for fifteen minutes of a scripted clock, each the worker package's own turn
(`_Turn`): its claim, its pacer's steps, the renewal its `stored`, `put` and `commit`
carry when one is due and its `renew` when none is, all sent through the worker's own
client, which waits out one refusal of an op before it gives up. The reader calls its
upstream as fast as the share allows, and every 30 s sends a page's `stored`, `put` and
`commit`. Every request first passes the inbound limiter with its default limits, keyed
as the transport keys it, and each share is the server's own answer (`TurnBudget`) on
the in-memory budget store. Four turns are never refused, renew at most once a renewal
point, and call only under a live hold, at the unknown-limit rate, at a declared rate
so low that a call is due less than once a share, and while the budget store does not
answer; eight run the namespace's poll bucket dry, and a refused turn calls nothing until
a renewal is answered."""

from __future__ import annotations

import asyncio
import importlib
import math
import random
from collections import Counter
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.ratelimit import Limiter, op_class_for
from server.core.upstream_budget import BudgetKey, Declared
from server.knowledge.app.source_worker_budget import WORKER_FEATURES, TurnBudget
from server.settings import settings
from tests.unit.clock_fake import ManualClock, idle_time
from tests.unit.upstream_budget_fake import FakeBudgets

ORG, NAMESPACE = "acme", "fleet-docs"
KEY = BudgetKey(ORG, "connection:0123456789abcdef/docs", "pages")
PAGE_EVERY_S = 30.0
TURN_S = 600.0
RUN_S = 900.0
_OPS = "knowledge.source.worker."
# The one assigned source every turn claims, as the claim answers it.
_SOURCE = {
    "namespace": NAMESPACE,
    "name": "docs",
    "source_id": "source-1",
    "reader": "pages",
    "profile_digest": "d" * 64,
    "ref": "docs",
    "generation": 1,
    "selection": "listed",
    "changed_since": False,
    "items": [{"id": "site"}],
    "full": True,
}
# The worker package is not installed beside the server's unit tests: it is imported from
# its directory, and needs nothing the server's environment lacks.
_WORKER = Path(__file__).resolve().parents[2] / "source_worker"


@pytest.fixture
def worker(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    monkeypatch.syspath_prepend(str(_WORKER))
    return SimpleNamespace(
        sync=importlib.import_module("loom_source_worker.sync"),
        client=importlib.import_module("loom_source_worker.loom_client"),
        types=importlib.import_module("loom_source_worker.sync_types"),
        budget=importlib.import_module("loom_source_worker.budget"),
    )


class _Fleet:
    def __init__(
        self, budgets: FakeBudgets, worker: SimpleNamespace, declared: Declared | None
    ) -> None:
        self.clock = ManualClock(t=1000.0)
        self.start = self.clock.t
        self.end = self.start + RUN_S
        self.base = budgets.now
        self.budgets, self.worker, self.declared = budgets, worker, declared
        self.limiter = Limiter(clock=self.clock)
        self.sent: Counter[str] = Counter()
        self.refused: Counter[str] = Counter()
        self.pages = self.calls = self.stopped = 0
        # Upstream calls made while the store held no live share for the turn: none may be.
        self.unshared = 0
        # The shortest time between two requests of one turn that asked for a share.
        self.closest = math.inf
        # Each claim's hold, and when the turn last asked for a share.
        self.turns: dict[str, TurnBudget] = {}
        self.asked: dict[str, float] = {}

    def _store_now(self) -> float:
        self.budgets.now = self.base + self.clock.t - self.start
        return self.budgets.now

    async def call_tool(self, request: dict[str, Any]) -> Any:
        """The op `request` names as the transport and the server answer it: refused as
        the transport refuses it when the inbound limiter's bucket for the op's class is
        spent, and otherwise answered with the share `TurnBudget` reserves when the
        request asks for one."""
        name, arguments = request["op"], request["arguments"]
        op, claim = name.removeprefix(_OPS), arguments.get("claim", "")
        self.sent[op] += 1
        want = arguments.get("budget_want_rps")
        if want is not None and claim:
            self.closest = min(self.closest, self.clock.t - self.asked[claim])
            self.asked[claim] = self.clock.t
        result = self.limiter.check(NAMESPACE, name, org=ORG)
        if not result.allowed:
            self.refused[op] += 1
            wait = max(1, math.ceil(result.retry_after_s))
            refusal = {"code": "RATE_LIMITED", "retry_after_s": wait}
            return self.worker.types.ToolResult(refusal, [], True)
        answer: dict[str, Any] = {"source_id": _SOURCE["source_id"], "status": "ok"}
        if op == "claim":
            n = len(self.turns) + 1
            claim = f"w1.1.claim-{n}"
            self.turns[claim] = TurnBudget(KEY, f"turn-{n}", self.declared)
            self.asked[claim] = self.clock.t
            ends_in = math.ceil(min(TURN_S, self.end - self.clock.t))
            answer = {
                "status": "claimed",
                "claim": claim,
                "turn_ends_in_s": ends_in + self.worker.sync.COMMIT_RESERVE_S,
                "source": _SOURCE,
                "server_features": list(WORKER_FEATURES),
            }
        budget = self.turns[claim]
        self._store_now()
        if arguments.get("done"):
            await budget.end()
        elif want is not None:
            answer["budget"] = (await budget.lease(want)).model_dump()
        return self.worker.types.ToolResult(answer, [], False)

    async def run_worker(self, n: int) -> None:
        """Turns back to back, until one is cut by the run's end."""
        loom = self.worker.client.ToolCallerLoom(self.call_tool, org=ORG, sleep=asyncio.sleep)
        while await self._turn(loom, n) < self.end:
            pass

    async def _turn(self, loom: Any, n: int) -> float:
        """One turn of the worker's own: answers the end its claim named."""
        sync, client = self.worker.sync, self.worker.client
        while True:  # a claim refused twice is sent again once its wait has passed
            try:
                claimed = await loom.claim([_SOURCE["reader"]], [_SOURCE["profile_digest"]])
                break
            except client.RateLimited as e:
                await asyncio.sleep(e.retry_after_s or 1)
        pacer = sync.Pacer(now=self.clock, sleep=asyncio.sleep, rand=random.Random(n))
        turn = sync._Turn(
            loom, None, claimed, sync.SyncLimits(), self.clock, pacer, wall=self.clock
        )
        holder, scope, seq = self.turns[claimed["claim"]].holder, turn._scope(), 0
        page_at = self.clock.t
        try:
            try:
                while True:
                    await turn._step()
                    self.calls += 1
                    hold = self.budgets.state(KEY).holds.get(holder)
                    self.unshared += (
                        hold is None or hold.rps <= 0 or hold.until <= self._store_now()
                    )
                    if self.clock.t >= page_at:
                        self.pages += 1
                        page_at, seq = self.clock.t + PAGE_EVERY_S, seq + 1
                        await turn._exchange(loom.stored, {**scope, "after": ""})
                        await turn._exchange(loom.put, {**scope, "document_id": f"doc-{seq}"})
                        await turn._exchange(loom.commit, {**scope, "seq": seq}, answers=True)
            except sync._Spent:
                pass
            done = {**scope, "seq": seq + 1, "done": True}
            await turn._exchange(loom.commit, done, renewal=False, answers=True)
        except client.LoomError:
            # An op refused twice stops the turn, as `run_turn` stops it: its hold lapses,
            # and its source is claimed again once its lease ends with the turn.
            self.stopped += 1
            await asyncio.sleep(max(0.0, turn._deadline - self.clock.t))
        return float(turn._deadline)

    async def run(self, turns: int) -> None:
        with idle_time(asyncio.get_running_loop(), self.clock):
            await asyncio.gather(*(self.run_worker(n) for n in range(turns)))

    def report(self, label: str) -> str:
        by_class = Counter({op_class_for(_OPS + op): 0 for op in self.sent})
        for op, count in self.sent.items():
            by_class[op_class_for(_OPS + op)] += count
        return (
            f"{label}, {RUN_S:.0f} s: sent {dict(self.sent)}, by class {dict(by_class)}, "
            f"refused {dict(self.refused)}, {self.stopped} turns stopped, "
            f"{self.calls} upstream calls"
        )


@pytest.mark.asyncio(loop_scope="function")
@pytest.mark.parametrize("declared", [None, Declared(0.1)], ids=["unknown", "declared-0.1"])
async def test_concurrent_turns_renew_within_buckets(
    upstream_budgets: FakeBudgets, worker: SimpleNamespace, declared: Declared | None
) -> None:
    lease = settings.upstream_budget_lease_seconds
    assert lease == 5
    fleet = _Fleet(upstream_budgets, worker, declared)
    await fleet.run(4)
    print(fleet.report(f"four turns, declared {declared}"))
    assert not fleet.refused and not fleet.stopped
    assert fleet.unshared == 0
    # A turn renews at most once a renewal point, whatever its rate.
    renew_low = worker.budget.RENEW_LOW
    assert fleet.closest >= renew_low * lease - 1e-6
    assert fleet.sent["renew"] <= 4 * RUN_S / (renew_low * lease)
    if declared is None:
        assert fleet.pages >= 4 * (RUN_S // PAGE_EVERY_S) - 4
        # The renewals ride on `renew`: the pages leave long gaps between exchanges.
        assert fleet.sent["renew"] > 5 * fleet.sent["stored"]


@pytest.mark.asyncio(loop_scope="function")
async def test_turns_renew_once_a_renewal_point_while_the_store_does_not_answer(
    upstream_budgets: FakeBudgets, worker: SimpleNamespace
) -> None:
    """Fails when a budget store that does not answer gives a share shorter than a lease:
    every turn would renew faster than under a granted share, and four turns would run
    the namespace's poll bucket dry for as long as the store is down."""
    upstream_budgets.down = True
    fleet = _Fleet(upstream_budgets, worker, None)
    await fleet.run(4)
    print(fleet.report("four turns, the store down"))
    assert not fleet.refused and not fleet.stopped
    assert fleet.calls == 0
    renew_every = worker.budget.RENEW_LOW * settings.upstream_budget_lease_seconds
    assert fleet.closest >= renew_every - 1e-6
    assert fleet.sent["renew"] <= 4 * RUN_S / renew_every


@pytest.mark.asyncio(loop_scope="function")
async def test_more_turns_than_the_bucket_holds_wait_for_their_renewals(
    upstream_budgets: FakeBudgets, worker: SimpleNamespace
) -> None:
    fleet = _Fleet(upstream_budgets, worker, None)
    await fleet.run(8)
    print(fleet.report("eight turns"))
    assert fleet.refused["renew"] > 0
    assert fleet.unshared == 0
