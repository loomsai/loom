"""The SDK's run live state: `RunClient.begin` and `RunClient.progress` send only the
fields given (a begin's presence choice is `on` unless told otherwise), and a run scope
opens its turn once on entry, in the async and the blocking form, beside the block: a
failed, cancelled or stalled report never fails or holds the block, a report the block
sends waits for it, and the close cancels one still in flight. A check carries its own id
and only the fields given, and a scope reports it as `run.progress` checks."""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime
from typing import Any

import pytest
from loom import Agent, SyncAgent
from loom.run import check, current_run


class _Transport:
    session_protection = None

    def __init__(
        self, *, progress_error: BaseException | None = None, progress_stall_s: float = 0.0
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.progress_error = progress_error
        self.progress_stall_s = progress_stall_s
        # Reports cancelled while they waited on their answer.
        self.cancelled = 0
        # For each report, how many reports had answered when it was sent.
        self.answered_before: list[int] = []
        self.answered = 0

    async def post(
        self, op_path: str, payload: dict[str, Any], idempotency_key: Any = None, **_: Any
    ) -> dict[str, Any]:
        self.calls.append((op_path, payload))
        if op_path == "/v1/run.progress" and self.progress_error is not None:
            raise self.progress_error
        if op_path == "/v1/run.progress":
            self.answered_before.append(self.answered)
            try:
                await asyncio.sleep(self.progress_stall_s)
            except asyncio.CancelledError:
                self.cancelled += 1
                raise
            self.answered += 1
        if op_path == "/v1/run.begin":
            return {"run_id": "run-1"}
        return {"run_id": payload.get("run_id", "")}

    async def close(self) -> None:
        pass

    def bodies(self, op_path: str) -> list[dict[str, Any]]:
        return [p for o, p in self.calls if o == op_path]


def _agent(transport: _Transport) -> Agent:
    agent = Agent(org="o", namespace="n", agent="ag", api_key="x")
    agent.transport = transport  # type: ignore[assignment]
    return agent


async def test_begin_sends_the_live_state_fields_only_when_set() -> None:
    t = _Transport()
    agent = _agent(t)
    await agent.run.begin(goal="g")
    await agent.run.begin(goal="g", presence=None)
    await agent.run.begin(
        goal="g", repo="github.com/acme/api", branch="main", task_id="T-1", presence="off"
    )
    bare, unchosen, full = t.bodies("/v1/run.begin")
    assert not {"repo", "branch", "head_sha", "base_commit", "task_id"} & set(bare)
    assert bare["presence"] == "on", "an SDK run chooses presence unless told otherwise"
    assert "presence" not in unchosen, "None sends no choice: the server keeps the stored one"
    assert {k: full[k] for k in ("repo", "branch", "task_id", "presence")} == {
        "repo": "github.com/acme/api",
        "branch": "main",
        "task_id": "T-1",
        "presence": "off",
    }
    assert "head_sha" not in full


async def test_progress_sends_only_the_fields_given() -> None:
    t = _Transport()
    await _agent(t).run.progress("r1", turn_open=False, waiting="", last_action="ran pytest")
    (body,) = t.bodies("/v1/run.progress")
    assert body == {
        "org": "o",
        "namespace": "n",
        "run_id": "r1",
        "turn_open": False,
        "waiting": "",
        "last_action": "ran pytest",
    }


async def test_an_async_scope_opens_its_turn_once_with_a_signal() -> None:
    t = _Transport()
    agent = _agent(t)
    async with agent.run_scope(goal="g") as run:
        assert run.run_id == "run-1"
        await run.progress(last_action="ran pytest")
        await run.progress(waiting="permission")
    reports = t.bodies("/v1/run.progress")
    (opened,) = [b for b in reports if "turn_open" in b]
    (action,) = [b for b in reports if "last_action" in b]
    (waited,) = [b for b in reports if "waiting" in b]
    assert (opened["run_id"], opened["turn_open"]) == ("run-1", True)
    assert "signal_seq" not in action, "only turn and wait reports carry a signal"
    assert waited["signal_seq"] > opened["signal_seq"]
    ops = [o for o, _ in t.calls]
    assert (ops[0], ops[-1], len(reports)) == ("/v1/run.begin", "/v1/run.complete", 3)


async def test_a_scopes_signals_keep_growing_within_one_millisecond(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The entry report takes its signal on entry, below the block's report's even within
    one millisecond."""
    import loom.run

    monkeypatch.setattr(loom.run.time, "time_ns", lambda: 5_000_000_000)
    t = _Transport()
    async with _agent(t).run_scope(goal="g") as run:
        await run.progress(turn_open=False)
    seqs = {b["turn_open"]: b["signal_seq"] for b in t.bodies("/v1/run.progress")}
    assert seqs == {True: 5_000, False: 5_001}


async def test_a_blocks_report_is_sent_once_the_entry_report_answered() -> None:
    """Until a run's first signal is stored, two reports read from one row take one
    version and the one that lands last stands: the block's report waits for the entry's,
    which a cancelled wait leaves running."""
    t = _Transport(progress_stall_s=0.05)
    async with _agent(t).run_scope(goal="g") as run:
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.01):
                await run.progress(doing="x")
        assert await run.progress(waiting="permission") == {"run_id": "run-1"}
    opened, waited = t.bodies("/v1/run.progress")
    assert (opened["turn_open"], waited["waiting"]) == (True, "permission")
    assert t.answered_before == [0, 1] and t.cancelled == 0


async def test_a_failed_report_never_fails_the_block() -> None:
    t = _Transport(progress_error=RuntimeError("ledger down"))
    async with _agent(t).run_scope(goal="g") as run:
        assert await run.progress(doing="x") is None
    assert t.bodies("/v1/run.complete")[0]["status"] == "completed"


async def test_a_misspelled_field_is_a_programming_error_not_a_failed_report() -> None:
    t = _Transport()
    async with _agent(t).run_scope(goal="g") as run:
        with pytest.raises(TypeError):
            await run.progress(doign="x")  # type: ignore[call-arg]


def test_a_blocking_scopes_report_blocks_and_follows_the_entry_report() -> None:
    """A blocking scope's `progress` shares the scope's signals and its wait for the
    entry report."""
    t = _Transport(progress_stall_s=0.05)
    with SyncAgent("o", "n", "ag", base_url="http://x", api_key="k") as sa:
        sa._agent.transport = t  # type: ignore[assignment]
        with sa.run_scope(goal="g") as run:
            assert run.progress(turn_open=False) == {"run_id": "run-1"}
            with pytest.raises(TypeError):
                run.progress(doign="x")
    opened, closed = t.bodies("/v1/run.progress")
    assert (opened["turn_open"], closed["turn_open"]) == (True, False)
    assert closed["signal_seq"] > opened["signal_seq"]
    assert t.answered_before == [0, 1]


def test_a_blocking_scope_opens_its_turn_once() -> None:
    t = _Transport()
    with SyncAgent("o", "n", "ag", base_url="http://x", api_key="k") as sa:
        sa._agent.transport = t  # type: ignore[assignment]
        with sa.run_scope(goal="g") as run:
            assert run.run_id == "run-1"
    (opened,) = t.bodies("/v1/run.progress")
    assert (opened["run_id"], opened["turn_open"]) == ("run-1", True)
    assert [o for o, _ in t.calls] == ["/v1/run.begin", "/v1/run.progress", "/v1/run.complete"]


async def test_a_cancelled_turn_report_never_fails_the_block() -> None:
    t = _Transport(progress_error=asyncio.CancelledError())
    async with _agent(t).run_scope(goal="g") as run:
        await asyncio.sleep(0)  # the report runs, and ends cancelled
        assert t.bodies("/v1/run.progress") and current_run() is run
    assert current_run() is None
    assert t.bodies("/v1/run.complete")[0]["status"] == "completed"


async def test_a_stalled_turn_report_never_holds_the_block() -> None:
    """A report paced, retried or unanswered for a minute: the block runs while it is in
    flight, and the close cancels it."""
    t = _Transport(progress_stall_s=60)
    async with asyncio.timeout(5), _agent(t).run_scope(goal="g"):
        await asyncio.sleep(0)  # the report is sent and waits on its answer
        assert t.bodies("/v1/run.progress") and t.cancelled == 0
    await asyncio.sleep(0)
    assert t.cancelled == 1
    assert t.bodies("/v1/run.complete")[0]["status"] == "completed"


def _blocking_block(t: _Transport, **agent: Any) -> list[str]:
    """The block of a blocking scope runs bound to its run and completes it; the ops sent."""
    with SyncAgent("o", "n", "ag", base_url="http://x", api_key="k", **agent) as sa:
        sa._agent.transport = t  # type: ignore[assignment]
        with sa.run_scope(goal="g") as run:
            assert current_run() is run
        assert current_run() is None
    return [o for o, _ in t.calls]


def test_a_cancelled_blocking_turn_report_never_fails_the_block() -> None:
    t = _Transport(progress_error=asyncio.CancelledError())
    assert _blocking_block(t)[-1] == "/v1/run.complete"
    assert t.bodies("/v1/run.complete")[0]["status"] == "completed"


def test_a_stalled_blocking_turn_report_never_holds_the_block() -> None:
    """No `call_timeout_s`: a block that waited on the report would wait a minute."""
    t = _Transport(progress_stall_s=60)
    started = time.monotonic()
    ops = _blocking_block(t)
    assert time.monotonic() - started < 5
    assert ops == ["/v1/run.begin", "/v1/run.progress", "/v1/run.complete"]
    assert t.cancelled == 1, "the close cancels the report"
    assert t.bodies("/v1/run.complete")[0]["status"] == "completed"


def test_a_check_carries_a_new_id_and_only_the_fields_given() -> None:
    first, second = check("pytest", "pass"), check("pytest", "pass")
    assert first["check_id"] != second["check_id"], "each check is its own"
    assert first == {**first, "name": "pytest", "result": "pass", "source": "agent"}
    assert set(first) == {"check_id", "name", "result", "source"}
    full = check(
        "pytest",
        "fail",
        command="pytest -q",
        summary="2 failed",
        requirement="R1",
        duration_ms=900,
        source="ci",
        check_id="c-1",
        ran_at="2026-12-01T10:00:00Z",
    )
    assert full == {
        "check_id": "c-1",
        "name": "pytest",
        "result": "fail",
        "source": "ci",
        "command": "pytest -q",
        "summary": "2 failed",
        "requirement": "R1",
        "duration_ms": 900,
        "ran_at": "2026-12-01T10:00:00Z",
    }


async def test_progress_and_complete_send_checks_only_when_given() -> None:
    t = _Transport()
    agent = _agent(t)
    one = check("ruff", "pass", check_id="c-1")
    await agent.run.progress("r1", doing="x")
    await agent.run.progress("r1", checks=[one])
    await agent.run.complete("r1", checks=[one])
    await agent.run.complete("r1")
    bare, checked = t.bodies("/v1/run.progress")
    closed, plain = t.bodies("/v1/run.complete")
    assert "checks" not in bare and "checks" not in plain
    assert checked["checks"] == closed["checks"] == [one]


async def test_progress_and_complete_send_commits_and_a_pr_only_when_given() -> None:
    t = _Transport()
    agent = _agent(t)
    one = {"sha": "a" * 40, "branch": "feat/x", "subject": "Add x"}
    await agent.run.progress("r1", doing="x")
    await agent.run.progress("r1", commits=[one], pr_number=42)
    await agent.run.complete("r1", commits=[one], pr_number=42)
    await agent.run.complete("r1")
    bare, linked = t.bodies("/v1/run.progress")
    closed, plain = t.bodies("/v1/run.complete")
    for body in (bare, plain):
        assert "commits" not in body and "pr_number" not in body
    assert linked["commits"] == closed["commits"] == [one]
    assert linked["pr_number"] == closed["pr_number"] == 42


async def test_a_commits_datetime_is_sent_as_iso_text() -> None:
    t = _Transport()
    agent = _agent(t)
    at = datetime(2030, 3, 1, 12, 0, tzinfo=UTC)
    made = {"sha": "a" * 40, "committed_at": at}
    await agent.run.progress("r1", commits=[made, {"sha": "b" * 40, "committed_at": "2030"}])
    await agent.run.complete("r1", commits=[made])
    (sent,) = t.bodies("/v1/run.progress")
    (closed,) = t.bodies("/v1/run.complete")
    assert [c["committed_at"] for c in sent["commits"]] == ["2030-03-01T12:00:00+00:00", "2030"]
    assert closed["commits"] == [{"sha": "a" * 40, "committed_at": "2030-03-01T12:00:00+00:00"}]
    assert made["committed_at"] is at, "the caller's dict is left as it was"
    json.dumps([sent, closed])  # encodes, as httpx's json= must


async def test_a_scope_reports_commits_and_its_pr() -> None:
    t = _Transport()
    async with _agent(t).run_scope(goal="g") as run:
        await run.progress(commits=[{"sha": "b" * 40}], pr_number=7)
    reported = t.bodies("/v1/run.progress")[-1]
    assert reported["commits"] == [{"sha": "b" * 40}] and reported["pr_number"] == 7


async def test_a_scopes_check_is_a_progress_report() -> None:
    t = _Transport()
    async with _agent(t).run_scope(goal="g") as run:
        await run.check("pytest", "fail", command="pytest -q", requirement="R1")
    _, reported = t.bodies("/v1/run.progress")
    (sent,) = reported["checks"]
    assert reported["run_id"] == "run-1" and "signal_seq" not in reported
    assert {k: sent[k] for k in ("name", "result", "command", "requirement", "source")} == {
        "name": "pytest",
        "result": "fail",
        "command": "pytest -q",
        "requirement": "R1",
        "source": "agent",
    }


def test_a_blocking_scopes_check_blocks() -> None:
    t = _Transport()
    with SyncAgent("o", "n", "ag", base_url="http://x", api_key="k") as sa:
        sa._agent.transport = t  # type: ignore[assignment]
        with sa.run_scope(goal="g") as run:
            assert run.check("ruff", "pass") == {"run_id": "run-1"}
    _, reported = t.bodies("/v1/run.progress")
    assert [c["name"] for c in reported["checks"]] == ["ruff"]


async def test_a_failed_check_report_never_fails_the_block() -> None:
    t = _Transport(progress_error=RuntimeError("ledger down"))
    async with _agent(t).run_scope(goal="g") as run:
        assert await run.check("pytest", "pass") is None
    assert t.bodies("/v1/run.complete")[0]["status"] == "completed"
