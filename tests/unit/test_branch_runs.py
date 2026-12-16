"""`runs_on_branch`: the caller's own runs that reported a repository and branch, active or
closed, with activity in the last 14 days, newest first, at most five."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.tasks.app import branch_runs
from server.tasks.app.branch_runs import BRANCH_RUNS_MAX, BRANCH_WINDOW_S, BranchRun

NOW = datetime(2026, 9, 11, 12, 0)
REPO = "0123456789"


@dataclass
class _Fleet:
    """The fleet read's answer, newest activity first, and the arguments of each read."""

    rows: list[dict[str, Any]] = field(default_factory=list)
    calls: list[dict[str, Any]] = field(default_factory=list)
    actors: list[str] = field(default_factory=lambda: ["human:ana@example.com"])

    def answer(self, *idle: tuple[str, timedelta]) -> None:
        self.rows += [
            {"namespace": "team", "run_id": run_id, "last_activity_at": NOW - ago}
            for run_id, ago in idle
        ]


@pytest.fixture
def fleet(monkeypatch: pytest.MonkeyPatch) -> _Fleet:
    fleet = _Fleet()

    async def states(ch: Any, org: str, namespaces: list[str], **kw: Any) -> list[Any]:
        fleet.calls.append({"org": org, "namespaces": namespaces, **kw})
        return fleet.rows

    async def spellings(org: str) -> list[str]:
        return fleet.actors

    monkeypatch.setattr(branch_runs.state_store, "namespace_states", states)
    monkeypatch.setattr(branch_runs, "own_actor_spellings", spellings)
    monkeypatch.setattr(branch_runs, "get_client", lambda: None)
    monkeypatch.setattr(branch_runs, "naive_utc_now_ms", lambda: NOW)
    return fleet


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("namespaces", "repo_id", "branch", "actors"),
    [
        (["team"], "", "feat/x", ["human:ana@example.com"]),
        (["team"], REPO, "", ["human:ana@example.com"]),
        (["team"], REPO, "\x00\x01", ["human:ana@example.com"]),  # blank once cleaned
        ([], REPO, "feat/x", ["human:ana@example.com"]),
        (["team"], REPO, "feat/x", []),  # no auth: the caller has no spelling
    ],
)
async def test_no_branch_or_repo_reads_nothing(
    fleet: _Fleet, namespaces: list[str], repo_id: str, branch: str, actors: list[str]
) -> None:
    fleet.actors = actors
    fleet.answer(("r1", timedelta(hours=1)))
    assert await branch_runs.runs_on_branch("o", namespaces, repo_id=repo_id, branch=branch) == []
    assert fleet.calls == []


@pytest.mark.asyncio
async def test_the_read_binds_the_callers_spellings_repository_and_branch(fleet: _Fleet) -> None:
    fleet.answer(("r1", timedelta(hours=1)))
    found = await branch_runs.runs_on_branch(
        "o", ["team", "mine", "team"], repo_id=REPO, branch="feat/x\x00"
    )
    assert found == [BranchRun("team", "r1", NOW - timedelta(hours=1))]
    assert fleet.calls == [
        {
            "org": "o",
            "namespaces": ["team", "mine"],
            "closed_within_s": BRANCH_WINDOW_S,
            "actors": fleet.actors,
            "repo_ids": [REPO],
            "branches": ["feat/x"],
        }
    ]


@pytest.mark.asyncio
async def test_active_run_idle_for_15_days_is_dropped(fleet: _Fleet) -> None:
    """The read keeps every active run; one with no activity in the window is past."""
    fleet.answer(("recent", timedelta(days=13)), ("idle", timedelta(days=15)))
    found = await branch_runs.runs_on_branch("o", ["team"], repo_id=REPO, branch="b")
    assert [r.run_id for r in found] == ["recent"]


@pytest.mark.asyncio
async def test_at_most_five(fleet: _Fleet) -> None:
    fleet.answer(*((f"r{i}", timedelta(minutes=i)) for i in range(BRANCH_RUNS_MAX + 2)))
    found = await branch_runs.runs_on_branch("o", ["team"], repo_id=REPO, branch="b")
    assert [r.run_id for r in found] == [f"r{i}" for i in range(BRANCH_RUNS_MAX)]
