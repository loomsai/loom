"""The `tier_lags` row the ingest pass writes: each watermark counted once per (mark,
tip) pair, the row written only when it changed, and counted again at the end of the
pass's work on an entry, so a pass that indexed part of what it owes leaves the entry
reading behind until the next pass."""

from __future__ import annotations

import asyncio
from datetime import timedelta
from typing import Any

import pytest

from server.code.app import index_status
from server.code.app.index import gitrepo, history_bound
from server.code.app.index import ingest_pass as w
from server.code.app.index import pass_budget as ingest_budget
from server.code.app.index import tier_lags as publisher
from server.code.domain.index import tier_lags
from server.core.datetimes import utc_now
from tests.unit.test_code_ingest_pass_budget import _cfg, _Clock, _StateRepo, _wire_run

TIP = "t" * 40
# first-parent history, oldest first: the tip is c500
COMMITS = [f"c{i}" for i in range(501)]


@pytest.fixture(autouse=True)
def _git(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """`commit_count_between` over COMMITS (TIP is c500); every call is kept."""
    calls: list[tuple[str, str]] = []

    async def count(git_dir: str, since: str, until: str) -> int:
        calls.append((since, until))
        if since == "broken":
            raise RuntimeError("git failed")
        tip = COMMITS[-1] if until == TIP else until
        return COMMITS.index(tip) - COMMITS.index(since)

    async def holds(git_dir: str, sha: str, **_: Any) -> bool:
        return False  # history the clone lacks: unknown, no degradation noted

    index_status._lag_cache.clear()
    monkeypatch.setattr(gitrepo, "commit_count_between", count)
    monkeypatch.setattr(gitrepo, "holds_commit", holds)
    yield calls
    index_status._lag_cache.clear()


def _row(repo: _StateRepo) -> tier_lags.TierLags | None:
    return tier_lags.parse(repo.state.get(tier_lags.KEY, ""))


def test_a_new_tip_counts_every_mark_and_the_same_tip_and_marks_run_no_git(
    _git: list[tuple[str, str]],
) -> None:
    repo = _StateRepo()
    repo.state.update({"git_head": "c450", "scip_commit_py": "c400"})
    asyncio.run(publisher.publish(repo, _cfg(), TIP))
    assert sorted(_git) == [("c400", TIP), ("c450", TIP)]
    assert _row(repo) == tier_lags.TierLags(
        TIP, {"git_head": ("c450", 50), "scip_commit_py": ("c400", 100)}
    )
    assert len(repo.writes) == 1

    _git.clear()
    index_status._lag_cache.clear()  # the row, not the process cache, saves the git
    asyncio.run(publisher.publish(repo, _cfg(), TIP))
    assert _git == [] and len(repo.writes) == 1


def test_only_a_moved_mark_is_counted_again(_git: list[tuple[str, str]]) -> None:
    repo = _StateRepo()
    repo.state.update({"git_head": "c450", "scip_commit_py": "c400"})
    asyncio.run(publisher.publish(repo, _cfg(), TIP))
    _git.clear()
    repo.state["git_head"] = "c480"
    asyncio.run(publisher.publish(repo, _cfg(), TIP))
    assert _git == [("c480", TIP)]
    assert _row(repo) == tier_lags.TierLags(
        TIP, {"git_head": ("c480", 20), "scip_commit_py": ("c400", 100)}
    )
    assert len(repo.writes) == 2


def test_a_failed_count_is_stored_unknown_and_counted_again(
    _git: list[tuple[str, str]],
) -> None:
    repo = _StateRepo()
    repo.state["git_head"] = "broken"
    asyncio.run(publisher.publish(repo, _cfg(), TIP))
    assert _row(repo) == tier_lags.TierLags(TIP, {"git_head": ("broken", -1)})
    _git.clear()
    asyncio.run(publisher.publish(repo, _cfg(), TIP))
    assert _git == [("broken", TIP)]


def test_a_partial_pass_leaves_the_entry_reading_behind(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The entry is 500 commits behind and the pass indexes 50 of them: the row holds the
    450 left, so the entry reads behind until the next pass, not 0 from its first commit."""
    clock = _Clock()
    cfg = _cfg("code-a")
    repo = _StateRepo()
    repo.state["git_head"] = "c0"
    plan = ingest_budget.RepoPass(cfg, repo, TIP, "c0", False, walk=False)
    real_post = w._post_steps
    _wire_run(monkeypatch, [cfg], {"code-a": plan}, clock)

    async def run_repo(cfg: Any, result: Any, budget: Any = None) -> Any:
        repo.state["clone_head"] = TIP
        await publisher.publish(repo, cfg, TIP)  # what `_run_repo` does after the fetch
        assert _row(repo) == tier_lags.TierLags(TIP, {"git_head": ("c0", 500)})
        return plan

    async def ingest_some(plans: list[Any], result: Any, budget: Any) -> None:
        repo.state["git_head"] = "c50"  # a watermark written per commit, cut after 50

    async def no_bound(cfg: Any, repo: Any) -> None:
        return None

    monkeypatch.setattr(w, "_run_repo", run_repo)
    monkeypatch.setattr(w, "ingest_round_robin", ingest_some)
    monkeypatch.setattr(w, "_post_steps", real_post)
    monkeypatch.setattr(history_bound, "publish", no_bound)
    asyncio.run(w.run_pass())

    assert _row(repo) == tier_lags.TierLags(TIP, {"git_head": ("c50", 450)})
    now = utc_now()
    state = {
        "git_head": {"value": "c50"},
        "clone_head": {"value": TIP, "updated_at": now - timedelta(seconds=60)},
        tier_lags.KEY: {"value": repo.state[tier_lags.KEY]},
    }
    assert tier_lags.known_lag(state, "git_head", now, publisher.max_age_s()) == 450
