"""An erasure step waits on its mutation by polling system.mutations: which failures fail
the step, which ones ClickHouse retries, and the bound that keeps such a wait inside the
`erasure_recovery` pass."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

import server.erasure.app.saga as saga
from server.erasure.store import census as erasure_census
from server.erasure.store import ledger as erasure_ledger
from server.erasure.store import mutations as erasure_mutations
from server.erasure.store import steps_memory as memory_steps
from server.erasure.workers import recovery
from server.settings import settings
from server.workers.registry import pass_deadline_seconds
from tests.unit.clock_fake import ManualClock, idle_time


def _mutation(reason: str = "", *, done: bool = False) -> dict[str, Any]:
    return {
        "mutation_id": "m9",
        "is_done": int(done),
        "parts_to_do": 0 if done else 1,
        "latest_fail_reason": reason,
    }


_DONE = _mutation(done=True)
_RUNNING = _mutation()
# A part that ran out of memory, which ClickHouse retries, and one that can never apply.
_OUT_OF_MEMORY = _mutation(
    "Code: 241. DB::Exception: Memory limit (total) exceeded: would use 1.80 GiB. "
    "(MEMORY_LIMIT_EXCEEDED) (version 26.11.1.1)"
)
_TYPE_MISMATCH = _mutation(
    "Code: 53. DB::Exception: Type mismatch in IN or VALUES section. (TYPE_MISMATCH)"
)


class _CH:
    """Counts 3 rows to mutate, and answers each poll of system.mutations with the next
    row of `polls`, then with the mutation done."""

    def __init__(self, polls: list[dict[str, Any]] | None = None) -> None:
        self.poll_rows = [[row] for row in polls or []]
        self.polls = 0

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        return {"n": 3}

    async def execute(self, sql: str, params: dict[str, Any] | None = None) -> None:
        return None

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        assert "FROM system.mutations" in sql
        self.polls += 1
        return self.poll_rows.pop(0) if self.poll_rows else [_DONE]


def _no_sleep(monkeypatch) -> None:
    async def _zero(_s: float) -> None:
        return None

    monkeypatch.setattr(erasure_mutations.asyncio, "sleep", _zero)


async def _wait(ch: _CH, **kw: Any) -> erasure_mutations.MutationRow | None:
    return await erasure_mutations.wait_for_mutation("loom.memory", "erasure:x", ch=ch, **kw)


async def test_a_mutation_that_keeps_failing_fails_the_step_with_the_reason(monkeypatch) -> None:
    _no_sleep(monkeypatch)
    ch = _CH([_TYPE_MISMATCH] * 4)
    with pytest.raises(erasure_mutations.MutationFailed, match="TYPE_MISMATCH"):
        await _wait(ch)
    assert ch.polls == 3


async def test_a_part_clickhouse_retries_for_memory_keeps_the_step_waiting(monkeypatch) -> None:
    _no_sleep(monkeypatch)
    ch = _CH([_OUT_OF_MEMORY] * 4)
    row = await _wait(ch)
    assert row is not None and row["is_done"] == 1 and ch.polls == 5


async def test_a_failure_after_memory_retries_fails_within_three_of_its_polls(monkeypatch) -> None:
    _no_sleep(monkeypatch)
    ch = _CH([_OUT_OF_MEMORY] * 3 + [_TYPE_MISMATCH] * 4)
    with pytest.raises(erasure_mutations.MutationFailed, match="TYPE_MISMATCH"):
        await _wait(ch)
    assert ch.polls == 6


async def test_a_memory_poll_between_failing_polls_does_not_restart_their_count(
    monkeypatch,
) -> None:
    _no_sleep(monkeypatch)
    ch = _CH([_TYPE_MISMATCH] * 2 + [_OUT_OF_MEMORY] + [_TYPE_MISMATCH] * 4)
    with pytest.raises(erasure_mutations.MutationFailed, match="TYPE_MISMATCH"):
        await _wait(ch)
    assert ch.polls == 4


async def test_failures_that_alternate_with_memory_fail_within_three_of_their_polls(
    monkeypatch,
) -> None:
    """One part runs out of memory and another can never apply, so the last failure
    alternates between them."""
    _no_sleep(monkeypatch)
    ch = _CH([_OUT_OF_MEMORY, _TYPE_MISMATCH, _TYPE_MISMATCH] * 50)
    with pytest.raises(erasure_mutations.MutationFailed, match="TYPE_MISMATCH"):
        await _wait(ch)
    assert ch.polls == 5


async def test_the_wait_warns_once_while_the_polls_keep_failing(monkeypatch, caplog) -> None:
    _no_sleep(monkeypatch)
    ch = _CH([_OUT_OF_MEMORY, _TYPE_MISMATCH] * 2 + [_OUT_OF_MEMORY])
    with caplog.at_level(logging.WARNING, logger=erasure_mutations.log.name):
        await _wait(ch)
    assert ch.polls == 6
    assert ["failed on a part" in r.getMessage() for r in caplog.records] == [True]


async def test_a_wait_past_the_budget_names_the_last_failure_reason(monkeypatch) -> None:
    _no_sleep(monkeypatch)
    ch = _CH([_OUT_OF_MEMORY] * 50)
    clock = iter([0.0, 0.0, 0.5, 1.0, 2.0, 5.0, 10.0])
    monkeypatch.setattr(erasure_mutations.time, "monotonic", lambda: next(clock, 10.0))
    with pytest.raises(erasure_mutations.MutationStillRunning, match="MEMORY_LIMIT_EXCEEDED"):
        await _wait(ch, wait_s=3.0)


async def test_a_mutation_still_running_past_the_budget_raises_not_hangs(monkeypatch) -> None:
    _no_sleep(monkeypatch)
    running = {"mutation_id": "m9", "is_done": 0, "parts_to_do": 3, "latest_fail_reason": ""}
    ch = _CH([running] * 50)
    clock = iter([0.0, 0.0, 0.5, 1.0, 2.0, 5.0, 10.0])
    monkeypatch.setattr(erasure_mutations.time, "monotonic", lambda: next(clock, 10.0))
    with pytest.raises(erasure_mutations.MutationStillRunning, match="parts_to_do=3"):
        await _wait(ch, wait_s=3.0)


async def test_a_mutation_never_observed_returns_none_after_the_grace(monkeypatch) -> None:
    _no_sleep(monkeypatch)
    ch = _CH()
    ch.poll_rows = [[]] * 50
    monkeypatch.setattr(erasure_mutations, "_MUTATION_FIRST_SEEN_GRACE_S", 0.0)
    assert await _wait(ch) is None
    assert ch.polls == 1


@pytest.fixture
async def _mutation_clock(monkeypatch) -> AsyncIterator[ManualClock]:
    """The loop and the mutation wait on one manual clock, which moves only while every
    task waits: a 1 s poll sleep moves it 1 s, and `asyncio.timeout` reads it. It starts
    on a whole second, so each 1 s and 5 s step lands exactly and the 45 s bound is
    reached on the poll the test expects."""
    loop = asyncio.get_running_loop()
    with idle_time(loop, ManualClock(t=float(math.ceil(loop.time())))) as clock:
        monkeypatch.setattr(erasure_mutations, "time", clock)
        yield clock


@pytest.mark.parametrize(
    "polls",
    [
        [_OUT_OF_MEMORY] * 200,
        [_OUT_OF_MEMORY] * 20 + [_TYPE_MISMATCH] + [_OUT_OF_MEMORY] * 200,
    ],
    ids=["out-of-memory", "another-reason-between"],
)
async def test_failing_polls_fail_the_step_after_their_bound(_mutation_clock, polls) -> None:
    ch = _CH(polls)
    began = _mutation_clock.monotonic()
    with pytest.raises(erasure_mutations.MutationFailed, match="MEMORY_LIMIT_EXCEEDED"):
        await _wait(ch)
    assert _mutation_clock.monotonic() - began == erasure_mutations._MUTATION_FAIL_WAIT_S


async def test_a_poll_without_a_failure_restarts_the_count_and_the_bound(_mutation_clock) -> None:
    # Polls at 0-30 s, then every 5 s: two type mismatches and memory to 29 s, a clean
    # poll at 30 s, then two type mismatches and memory to 70 s, and done at 75 s.
    ch = _CH(
        [_TYPE_MISMATCH] * 2
        + [_OUT_OF_MEMORY] * 28
        + [_RUNNING]
        + [_TYPE_MISMATCH] * 2
        + [_OUT_OF_MEMORY] * 6
    )
    row = await _wait(ch)
    assert row is not None and row["is_done"] == 1 and ch.polls == 40


@pytest.mark.usefixtures("no_mirrors")
async def test_a_mutation_out_of_memory_does_not_hold_the_recovery_pass(
    monkeypatch, _mutation_clock
) -> None:
    """Under the shortest pass deadline, `erasure_recovery` fails the step of a mutation
    that keeps running out of memory, counts the attempt and resumes the next saga."""
    monkeypatch.setattr(settings, "erasure_recovery_interval_seconds", 1)
    ran: list[str] = []
    checkpoints: list[dict[str, Any]] = []

    def stuck_row(erasure_id: str) -> dict[str, Any]:
        return {
            "id": erasure_id,
            "org": "o",
            "scope_type": "namespace",
            "scope_value": "lme-1",
            "requester": "cli",
            "actor": "",
            "urgency": "normal",
            "attempts": 0,
            "steps_completed": [],
            "requested_at": datetime.now(UTC).replace(tzinfo=None),
        }

    async def stuck(**kw):
        return [stuck_row("e1"), stuck_row("e2")]

    async def none(**kw):
        return []

    async def one_step(org, namespace, *, completed, row, verify=None, external=True):
        ran.append(row["id"])
        ch = _CH([_OUT_OF_MEMORY] * 200 if row["id"] == "e1" else [])
        return [
            await saga._do_step(
                step_name="memory.tombstone",
                step_fn=lambda: memory_steps.delete_memory_by_namespace(org, namespace, ch=ch),
                completed=completed,
                row=row,
            )
        ]

    async def record(**kw):
        checkpoints.append(kw)

    async def nothing(*args, **kw):
        return None

    async def no_residue(*args, **kw):
        return {}

    monkeypatch.setattr(erasure_ledger, "list_stuck_in_progress", stuck)
    monkeypatch.setattr(erasure_ledger, "list_unabandoned_exhausted", none)
    monkeypatch.setattr(saga, "_saga_namespace", one_step)
    monkeypatch.setattr(saga, "checkpoint", record)
    monkeypatch.setattr(saga.audit, "emit", nothing)
    monkeypatch.setattr(saga.webhooks, "announce_erasure", nothing)
    monkeypatch.setattr(erasure_census, "residue_census", no_residue)
    monkeypatch.setattr(erasure_census, "table_residue", no_residue)
    # As the supervisor runs a pass (`_bounded_pass`).
    async with asyncio.timeout(pass_deadline_seconds("erasure_recovery")):
        res = await recovery.run_pass(recovery.RecoveryConfig())
    assert ran == ["e1", "e2"] and res.resumed == 2 and res.completed == 1
    (failed,) = [c for c in checkpoints if c["status"] == "failed"]
    assert failed["row"]["id"] == "e1" and failed["row"]["attempts"] == 1
    assert failed["failure_reason"] == "memory.tombstone: MutationFailed"
