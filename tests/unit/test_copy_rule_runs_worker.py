"""The copy rule schedule worker's pass over a stubbed store: what holds it, what it
counts and where it stops. The due read answers the keys a test sets, and each run is
the answer a test scripts, so no statement and no rule is real here; the pass against
real rows is `tests/integration/test_copy_rule_runs_worker.py`.
"""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.memory.app.copy_rule_unattended import UnattendedRun
from server.memory.app.copy_rules import COPY_RULE_RUNS_MIGRATION
from server.memory.domain.provenance import is_pipeline_actor
from server.memory.workers import copy_rule_runs as worker
from server.settings import settings
from server.workers import pass_context

ORG, TEAM = "acme", "team"
# The pass's bounds of runs and seconds in these tests, set by the `world` fixture.
MAX_RUNS = 10
MAX_SECONDS = 60
RAN = UnattendedRun("recorded", outcome="ran")
WAITING = UnattendedRun("recorded", outcome="waiting", reason="deferred")
FAILED = UnattendedRun("recorded", outcome="failed", reason="error")
REFUSED = UnattendedRun("recorded", outcome="refused", reason="conditions_unreadable")
RAISES = RuntimeError("the claim was lost")
IDLE = {
    "rules": 0,
    "runs": 0,
    "ran": 0,
    "waiting": 0,
    "refused": 0,
    "failed": 0,
    "skipped": 0,
    "errors": 0,
    "stopped_at": "",
    "still_due": 0,
}


class _World:
    """The due rules a pass reads, what each run answers by rule id (an exception is
    raised), and what the pass asked."""

    def __init__(self) -> None:
        self.due: list[str] = []
        self.answers: dict[str, Any] = {}
        self.limits: list[int] = []
        self.ran: list[dict[str, Any]] = []
        self.fleet: list[int] = []
        self.rolled_out = True
        self.clock = 0.0
        # Seconds one run takes on the pass's clock.
        self.run_seconds = 0.0
        # What each pass told the supervisor: the keywords of a behind mark, "idle".
        self.behind: list[dict[str, Any]] = []
        self.idle: list[str] = []


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> _World:
    w = _World()

    async def due(now: datetime, limit: int, **_: Any) -> list[tuple[str, str, str]]:
        w.limits.append(limit)
        return [(ORG, TEAM, rule_id) for rule_id in w.due[:limit]]

    async def run_unattended(rule: dict[str, Any], **named: Any) -> UnattendedRun:
        w.ran.append({**rule, **{k: v for k, v in named.items() if k != "now"}})
        w.clock += w.run_seconds
        answer = w.answers.get(rule["rule_id"], UnattendedRun("recorded", outcome="ran"))
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def fleet_at(_: Any, migration: int) -> bool:
        w.fleet.append(migration)
        return w.rolled_out

    monkeypatch.setattr(worker.repo, "due", due)
    monkeypatch.setattr(worker, "run_unattended", run_unattended)
    monkeypatch.setattr(worker, "fleet_at", fleet_at)
    monkeypatch.setattr(worker, "get_client", lambda: None)
    monkeypatch.setattr(pass_context, "mark_behind", lambda **named: w.behind.append(named))
    monkeypatch.setattr(pass_context, "mark_idle", lambda: w.idle.append("idle"))
    # The pass's own clock, not the process's: the event loop reads the real one.
    monkeypatch.setattr(worker, "time", SimpleNamespace(monotonic=lambda: w.clock))
    monkeypatch.setattr(settings, "copy_rule_runs_enabled", True)
    monkeypatch.setattr(settings, "copy_rule_runs_max_runs_per_pass", MAX_RUNS)
    monkeypatch.setattr(settings, "copy_rule_runs_pass_seconds", MAX_SECONDS)
    return w


async def test_a_pass_counts_each_run_by_what_it_recorded(world: _World) -> None:
    world.due = ["a", "b", "c", "d", "e", "f", "g", "h"]
    world.answers = {
        "b": UnattendedRun("recorded", outcome="waiting", reason="deferred"),
        "c": UnattendedRun("recorded", outcome="refused", reason="owner_revoked"),
        "d": UnattendedRun("recorded", outcome="failed", reason="error"),
        "e": UnattendedRun("not_scheduled"),
        "f": UnattendedRun("not_due"),
        "g": UnattendedRun("busy"),
        "h": RuntimeError("the claim was lost"),
    }
    done = await worker.run_pass()
    assert done == {
        "rules": 8,
        "runs": 4,
        "ran": 1,
        "waiting": 1,
        "refused": 1,
        "failed": 1,
        "skipped": 3,
        "errors": 1,
        "stopped_at": "",
        "still_due": 0,
    }
    # Every run names the rule by its key alone, as the schedule's, under the worker's
    # own name, with the one retry of a failed attempt.
    assert world.ran[0] == {
        "org": ORG,
        "namespace": TEAM,
        "rule_id": "a",
        "trigger": "schedule",
        "requester": "process:copy-rule-runs",
        "retries": 1,
    }
    assert [run["rule_id"] for run in world.ran] == world.due
    assert world.limits == [MAX_RUNS + 1]
    assert world.fleet == [COPY_RULE_RUNS_MIGRATION]


async def test_the_workers_actor_is_a_pipeline_and_no_principal() -> None:
    assert worker.ACTOR == "process:copy-rule-runs" and is_pipeline_actor(worker.ACTOR)


async def test_a_pass_that_is_turned_off_or_waits_for_the_rollout_reads_no_rule(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The switch is read first and by each pass, the fleet second; with either false
    the pass reads no rule and is idle. A pass that follows with both true runs."""
    world.due = ["a"]
    marked: list[str] = []
    monkeypatch.setattr(pass_context, "mark_idle", lambda: marked.append("idle"))
    monkeypatch.setattr(settings, "copy_rule_runs_enabled", False)
    assert await worker.run_pass() == {"idle": "turned_off"}
    assert (world.fleet, world.limits, world.ran, marked) == ([], [], [], ["idle"])
    monkeypatch.setattr(settings, "copy_rule_runs_enabled", True)
    world.rolled_out = False
    assert await worker.run_pass() == {"idle": "rollout"}
    assert (len(world.fleet), world.limits, world.ran, marked) == (1, [], [], ["idle"] * 2)
    world.rolled_out = True
    assert (await worker.run_pass())["runs"] == 1
    assert marked == ["idle"] * 2
    # No rule due: one read, no run, idle.
    world.due = []
    assert await worker.run_pass() == IDLE
    assert marked == ["idle"] * 3


async def test_a_pass_stops_at_its_bound_of_runs_and_says_work_was_left(world: _World) -> None:
    world.due = [f"rule-{n:03d}" for n in range(MAX_RUNS + 30)]
    done = await worker.run_pass()
    assert done == {
        **IDLE,
        "rules": MAX_RUNS,
        "runs": MAX_RUNS,
        "ran": MAX_RUNS,
        "stopped_at": "runs",
        "still_due": 1,
    }
    assert [run["rule_id"] for run in world.ran] == world.due[:MAX_RUNS]
    assert world.behind == [{"despite_failures": True}]
    # Exactly the bound due: every one runs, nothing is left and the pass is not behind.
    del world.ran[:]
    world.due = world.due[:MAX_RUNS]
    done = await worker.run_pass()
    assert (done["runs"], done["stopped_at"], done["still_due"]) == (MAX_RUNS, "", 0)
    assert world.behind == [{"despite_failures": True}]


async def test_a_pass_starts_no_run_after_its_seconds(world: _World) -> None:
    """Each run takes 25 seconds of the pass's clock and the bound is MAX_SECONDS: the
    third starts at 50 and the fourth, at 75, is not started. The run in flight at the
    bound ends."""
    world.due = ["a", "b", "c", "d", "e"]
    world.run_seconds = 25.0
    done = await worker.run_pass()
    assert done == {
        **IDLE,
        "rules": 5,
        "runs": 3,
        "ran": 3,
        "stopped_at": "seconds",
        "still_due": 2,
    }
    assert [run["rule_id"] for run in world.ran] == ["a", "b", "c"]
    assert world.behind == [{"despite_failures": True}]


@pytest.mark.parametrize(
    ("answer", "behind", "idle"),
    [
        pytest.param(lambda n, last: RAN, True, False, id="all_ran"),
        # Refusals are decided before a store that can be down is read for live memory.
        pytest.param(lambda n, last: REFUSED, True, False, id="all_refused"),
        # One rule raises on every pass: the others still move.
        pytest.param(lambda n, last: RAISES if n == 0 else RAN, True, False, id="one_raised"),
        # One evaluation ran, so the store answered: the failed rules are due in an hour.
        pytest.param(
            lambda n, last: RAN if n == last else FAILED, True, False, id="failed_and_ran"
        ),
        # A deferral comes out of the evaluation, so it is progress too.
        pytest.param(
            lambda n, last: WAITING if n == last else FAILED, True, False, id="failed_and_waiting"
        ),
        # A store outage records `failed` runs: no pass every minute against it.
        pytest.param(lambda n, last: FAILED, False, False, id="all_failed"),
        pytest.param(
            lambda n, last: REFUSED if n == last else FAILED, False, False, id="failed_and_refused"
        ),
        pytest.param(lambda n, last: RAISES, False, True, id="all_raised"),
        # A lease handover is not work moved.
        pytest.param(lambda n, last: UnattendedRun("busy"), False, True, id="all_busy"),
    ],
)
async def test_a_pass_stopped_at_its_bound_is_behind_only_when_it_moved_work(
    world: _World, answer: Any, behind: bool, idle: bool
) -> None:
    """A pass that left due rules is behind when a run reached the evaluation (`ran` or
    `waiting`) or every recorded run was refused, even when another run raised."""
    world.due = [f"rule-{n:03d}" for n in range(MAX_RUNS + 5)]
    world.answers = {rule: answer(n, MAX_RUNS - 1) for n, rule in enumerate(world.due)}
    done = await worker.run_pass()
    assert (done["stopped_at"], done["still_due"]) == ("runs", 1)
    assert world.behind == ([{"despite_failures": True}] if behind else [])
    assert world.idle == (["idle"] if idle else [])


async def test_the_bounds_are_read_at_each_pass(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "copy_rule_runs_max_runs_per_pass", 3)
    monkeypatch.setattr(settings, "copy_rule_runs_pass_seconds", 10)
    world.due = [f"rule-{n}" for n in range(10)]
    done = await worker.run_pass()
    assert (world.limits, done["rules"], done["runs"], done["stopped_at"]) == ([4], 3, 3, "runs")
    # Runs of 6 seconds: the third would start at 12, past the 10.
    monkeypatch.setattr(settings, "copy_rule_runs_max_runs_per_pass", 5)
    world.run_seconds = 6.0
    done = await worker.run_pass()
    assert (world.limits[-1], done["runs"], done["stopped_at"]) == (6, 2, "seconds")


async def test_a_bound_changed_during_a_pass_applies_from_the_next(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(settings, "copy_rule_runs_max_runs_per_pass", 3)
    world.due = [f"rule-{n}" for n in range(10)]
    run = worker.run_unattended

    async def lowering(rule: dict[str, Any], **named: Any) -> UnattendedRun:
        monkeypatch.setattr(settings, "copy_rule_runs_max_runs_per_pass", 1)
        return await run(rule, **named)

    monkeypatch.setattr(worker, "run_unattended", lowering)
    assert (await worker.run_pass())["runs"] == 3
    assert (await worker.run_pass())["runs"] == 1
    assert world.limits == [4, 2]


async def test_a_stop_ends_the_pass_before_the_next_rule(
    world: _World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.due = ["a", "b", "c"]

    def stop_after_one() -> None:
        if world.ran:
            raise pass_context.PassStopped

    monkeypatch.setattr(pass_context, "check_stop", stop_after_one)
    with pytest.raises(pass_context.PassStopped):
        await worker.run_pass()
    assert [run["rule_id"] for run in world.ran] == ["a"]
