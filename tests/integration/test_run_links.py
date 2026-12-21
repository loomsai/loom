"""A run's commits and pull requests end to end.

Through the server: `run.progress` stores a run's commits once a sha, `run.get` answers
them pending with the cause, and the PR number the run names links them.

In this process, against the same ClickHouse, with a registered repository and a git
mirror on disk: the PR history worker's steps resolve pending commits by branch (a
squash merge of commits pushed before the PR was opened, and never the older PR of a
reused branch name), by a `Loom-Run:` trailer (a fork's PR, whose head branch is
unknown), as a direct push to the trunk, and a link written after its PR was ingested
resolves on the next pass.

Needs LOOM_BASE_URL and the deployment's code repository (LOOM_CODE_ORG).
"""

from __future__ import annotations

import os
import subprocess
import sys
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

from tests.integration._resources import unique_org  # noqa: E402

REMOTE = "https://github.com/acme/widgets.git"


def _sha() -> str:
    return uuid.uuid4().hex + uuid.uuid4().hex[:8]


def _ago(hours: float) -> datetime:
    return datetime.now(UTC).replace(microsecond=0) - timedelta(hours=hours)


# ------------------------------------------------------------ through the server


@pytest.fixture
async def agent(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[Any]:
    from loom import Agent

    org = os.environ.get("LOOM_CODE_ORG") or pytest.skip("LOOM_CODE_ORG unset: no code repo")
    code_ns = os.environ.get("LOOM_CODE_NAMESPACE") or "code-ci"
    ns = f"run-links-{uuid.uuid4().hex[:8]}"
    async with Agent(
        org=org,
        namespace=ns,
        agent="w",
        base_url=control_plane_url,
        api_key=mint_test_token(org=org, namespaces=[ns, code_ns]),
    ) as a:
        yield a


@pytest.mark.asyncio
async def test_reported_commits_read_back_pending_then_link_to_the_named_pr(agent: Any) -> None:
    repo = os.environ.get("LOOM_CODE_REPO") or "example/ci"
    begun = await agent.run.begin(goal="Fix the billing export", repo=repo, branch="feat/export")
    run_id = str(begun["run_id"])
    a, b = _sha(), _sha()
    commits = [
        {"sha": a.upper(), "subject": "Add the export", "committed_at": _ago(2).isoformat()},
        {"sha": b, "subject": "Test the export"},
    ]
    out = await agent.run.progress(run_id, commits=commits)
    assert out["commits_recorded"] == 2 and out["skipped"] == []
    # A replay stores no sha twice.
    again = await agent.run.progress(run_id, commits=commits)
    assert again["commits_recorded"] == 0

    got = await agent.run.get(run_id)
    code = got["code"]
    # One call's commits share the time they were recorded, and read in sha order.
    assert [(c["sha"], c["state"], c["branch"]) for c in code["commits"]] == sorted(
        [(a, "pending", "feat/export"), (b, "pending", "feat/export")]
    )
    first = next(c for c in code["commits"] if c["sha"] == a)
    assert first["subject"] == "Add the export"
    assert first["committed_at"].startswith(_ago(2).strftime("%Y-%m-%dT%H"))
    assert {p["sha"] for p in code["pending"]} == {a, b}
    assert {p["cause"] for p in code["pending"]} <= {"pr_history_off", "not_merged"}

    closed = await agent.run.complete(run_id, status="completed", pr_number=4821)
    assert closed["commits_recorded"] == 0
    code = (await agent.run.get(run_id))["code"]
    assert [(c["sha"], c["state"], c["pr_number"], c["source"]) for c in code["commits"]] == sorted(
        [(a, "linked", 4821, "explicit"), (b, "linked", 4821, "explicit")]
    )
    assert [(p["pr_number"], p["source"]) for p in code["prs"]] == [(4821, "explicit")]
    assert code["pending"] == []


@pytest.mark.asyncio
async def test_a_run_with_no_repository_names_its_commits_in_skipped(agent: Any) -> None:
    run_id = str((await agent.run.begin(goal="No repository"))["run_id"])
    out = await agent.run.progress(run_id, commits=[{"sha": _sha()}], pr_number=3)
    assert out["commits_recorded"] == 0
    assert out["skipped"] == ["commits: run has no repository", "pr_number: run has no repository"]
    assert (await agent.run.get(run_id))["code"] == {"commits": [], "prs": [], "pending": []}


# ------------------------------------------------------------ the worker's steps


def _git(cwd: Path, *args: str) -> str:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
    }
    done = subprocess.run(
        ["git", *args], cwd=cwd, env=env, capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


def _mirror(tmp_path: Path, fork_run: str) -> tuple[Path, str, str]:
    """A bare mirror whose trunk holds a direct push and a fork PR's squash merge naming
    `fork_run` in its trailer: (mirror, direct push, squash merge)."""
    bare, work = tmp_path / "widgets.git", tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(bare)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(work)], check=True)
    (work / "README").write_text("widgets\n")
    _git(work, "add", "README")
    _git(work, "commit", "-q", "-m", "Push the fix straight to main")
    direct = _git(work, "rev-parse", "HEAD")
    (work / "fix.py").write_text("fixed = True\n")
    _git(work, "add", "fix.py")
    _git(work, "commit", "-q", "-m", "Fix the fork's case (#21)", "-m", f"Loom-Run: {fork_run}")
    squash = _git(work, "rev-parse", "HEAD")
    _git(work, "push", "-q", str(bare), "main:main")
    return bare, direct, squash


@pytest.fixture
async def widgets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, control_plane_url: str
) -> AsyncIterator[dict[str, Any]]:
    """`acme/widgets` registered under a fresh org with its trunk and a git mirror; PR
    history on; handlers run in this process."""
    from server.code.domain.index.repos import RepoConfig, set_registry_repos
    from server.core.ch import get_client
    from server.settings import settings

    await get_client().connect()
    monkeypatch.setattr(settings, "code_pr_history_enabled", True)
    org = unique_org("runlinks")
    trunk, mem = f"code-widgets-{uuid.uuid4().hex[:6]}", f"agent-{uuid.uuid4().hex[:6]}"
    fork_run = f"run-fork-{uuid.uuid4().hex[:8]}"
    bare, direct, squash = _mirror(tmp_path, fork_run)
    entry = RepoConfig(
        org=org,
        namespace=trunk,
        repo="acme/widgets",
        git_dir=str(bare),
        git_remote=REMOTE,
        git_branch="main",
        path_prefixes=("",),
        github_token="",
        source="registry",
    )
    set_registry_repos([entry], frozenset())
    yield {
        "org": org,
        "trunk": trunk,
        "mem": mem,
        "cfg": entry,
        "fork_run": fork_run,
        "direct": direct,
        "squash": squash,
    }
    set_registry_repos([], frozenset())


async def _begin(w: dict[str, Any], run_id: str, branch: str) -> None:
    from server.tasks.api.models_run import RunBeginInput
    from server.tasks.app.run import handle_run_begin

    await handle_run_begin(
        RunBeginInput(
            org=w["org"],
            namespace=w["mem"],
            agent="claude",
            goal="widgets",
            run_id=run_id,
            repo=REMOTE,
            branch=branch,
        )
    )


async def _report(
    w: dict[str, Any], run_id: str, *commits: dict[str, Any], pr_number: int | None = None
) -> int:
    from server.tasks.api.models_run import RunProgressInput
    from server.tasks.app.run_progress import handle_run_progress

    out = await handle_run_progress(
        RunProgressInput(
            org=w["org"],
            namespace=w["mem"],
            run_id=run_id,
            commits=list(commits),
            pr_number=pr_number,
        )
    )
    assert out.skipped == [], out.skipped
    return out.commits_recorded


async def _code(w: dict[str, Any], run_id: str) -> Any:
    from server.tasks.api.models_run import RunGetInput
    from server.tasks.app.run import handle_run_get

    got = await handle_run_get(RunGetInput(org=w["org"], namespace=w["mem"], run_id=run_id))
    assert got.found
    return got.code


async def _ingest(w: dict[str, Any], *prs: dict[str, Any]) -> None:
    from server.code.store.index.base import CodeRepoBase
    from server.code.store.index.rows import pr_history_row

    await CodeRepoBase().insert_rows(
        "code_pr_history",
        [
            pr_history_row(
                org=w["org"],
                namespace=w["trunk"],
                title=f"PR {p['pr_number']}",
                body_excerpt="",
                author="dana",
                files=["src/widgets.py"],
                target_branch="main",
                opened_at=p["merged_at"] - timedelta(hours=1),
                **p,
            )
            for p in prs
        ],
    )


async def _pass(w: dict[str, Any]) -> Any:
    from server.code.app import run_links
    from server.code.store.index import CodeRepo

    result = SimpleNamespace(errors=[], links_resolved=0, links_pending=0, trailers_ambiguous=0)
    await run_links.resolve_pending(w["cfg"], CodeRepo(), result)
    assert result.errors == []
    return result


@pytest.mark.asyncio
async def test_the_pr_history_resolves_branch_trailer_and_direct_links(
    widgets: dict[str, Any],
) -> None:
    from server.clients.github import MergedPR
    from server.code.app import run_links

    w = widgets
    main_run, fork_run = f"run-main-{uuid.uuid4().hex[:8]}", w["fork_run"]
    await _begin(w, main_run, "feat/x")
    await _begin(w, fork_run, "fix-fork")
    a, b = _sha(), _sha()
    # Pushed before the PR was opened in the browser, then squash merged.
    assert (
        await _report(
            w,
            main_run,
            {"sha": a, "committed_at": _ago(48).isoformat()},
            {"sha": b, "committed_at": _ago(24).isoformat()},
            {"sha": w["direct"], "branch": "main", "committed_at": _ago(1).isoformat()},
        )
        == 3
    )
    fork_commit = _sha()
    assert (
        await _report(w, fork_run, {"sha": fork_commit, "committed_at": _ago(5).isoformat()}) == 1
    )

    merged = _ago(0.5).replace(tzinfo=None)
    await _ingest(
        w,
        # An older PR of a reused branch name, merged before the commits.
        {"pr_number": 5, "merged_at": merged - timedelta(days=10), "head_ref": "feat/x"},
        {"pr_number": 10, "merged_at": merged, "head_ref": "feat/x", "merge_commit_sha": _sha()},
        {"pr_number": 21, "merged_at": merged, "head_ref": "", "merge_commit_sha": w["squash"]},
    )
    fork_pr = MergedPR(
        number=21,
        title="Fix the fork's case",
        author="eve",
        labels=[],
        merge_commit_sha=w["squash"],
        merged_at=merged.replace(tzinfo=UTC),
        updated_at=merged.replace(tzinfo=UTC),
        body=f"Fixes the fork's case.\r\n\r\nLoom-Run: {fork_run}\r\n",
        head_ref="",
    )
    assert await run_links.record_trailers(w["cfg"], [fork_pr]) == (1, 0)
    assert await run_links.record_trailers(w["cfg"], [fork_pr]) == (0, 0), "a re-ingest writes none"

    result = await _pass(w)
    assert (result.links_resolved, result.links_pending) == (4, 0)

    code = await _code(w, main_run)
    assert {(c.sha, c.state, c.pr_number, c.source) for c in code.commits} == {
        (a, "linked", 10, "branch"),
        (b, "linked", 10, "branch"),
        (w["direct"], "direct", 0, "direct"),
    }
    (pr,) = code.prs
    assert (pr.pr_number, pr.source, pr.merged) == (10, "branch", True)
    assert code.pending == []
    fork = await _code(w, fork_run)
    assert [(c.sha, c.pr_number, c.source) for c in fork.commits] == [(fork_commit, 21, "trailer")]
    assert [(p.pr_number, p.merge_sha) for p in fork.prs] == [(21, w["squash"])]

    # The runs of the PRs, as a code answer lists them.
    linked = await run_links.linked_runs(
        w["org"], run_links.repo_id_of_entry(w["cfg"]), prs=[10, 21], direct_shas=[w["direct"]]
    )
    assert {pr: [v["run_id"] for v in views] for pr, views in linked.by_pr.items()} == {
        0: [main_run],
        10: [main_run],
        21: [fork_run],
    }
    assert linked.by_pr[21][0]["link_source"] == "trailer"


@pytest.mark.asyncio
async def test_trailer_in_a_decisions_block_links_the_run(
    widgets: dict[str, Any], monkeypatch: pytest.MonkeyPatch, ch_client: Any
) -> None:
    """With no git hook, a merged PR whose description ends with a Loom decisions block
    naming the run links it after the PR history pass, by the block's `Loom-Run:` line.
    The stored excerpt and linked issues hold nothing from the block."""
    from server.clients.github import MergedPR
    from server.code.store.index import CodeRepo
    from server.code.workers import pr_history
    from server.memory.domain import pr_block

    w = widgets
    run_id = f"run-block-{uuid.uuid4().hex[:8]}"
    await _begin(w, run_id, "feat/cache")
    entry = pr_block.BlockEntry(
        key="decision:" + "ab" * 8,
        stage="decided",
        outcome="Keep the widgets cache warm, fixes #12",
        scenario="Widget cache on deploy.",
        reasoning="A cold cache costs 2 s on the first request.",
        alternatives=(),
    )
    block = pr_block.render([entry], (), more=0, private=0, run_ids=[run_id]).text
    merged = _ago(0.5)
    pr = MergedPR(
        number=31,
        title="Keep the widgets cache warm",
        author="dana",
        labels=[],
        merge_commit_sha=_sha(),
        merged_at=merged,
        updated_at=merged,
        opened_at=merged - timedelta(hours=1),
        files=["src/widgets.py"],
        body=f"Fixes #3.\n\n{block}\n",
        target_branch="main",
    )

    async def merged_prs(_cfg: Any, _since: Any) -> list[MergedPR]:
        return [pr]

    monkeypatch.setattr(pr_history, "_merged_prs", merged_prs)
    result = pr_history.CodePrHistoryResult()
    keep = pr_history.KeepOut(w["cfg"], pr_history.WORKER_ACTOR)
    assert await pr_history._sync_repo(w["cfg"], CodeRepo(), result, keep)
    assert (result.prs_upserted, result.trailer_markers, result.errors) == (1, 1, [])

    code = await _code(w, run_id)
    assert [(p.pr_number, p.source, p.merged) for p in code.prs] == [(31, "trailer", True)]
    (row,) = ch_client.query(
        "SELECT body_excerpt, linked_issues FROM loom.code_pr_history FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String} AND pr_number = 31",
        parameters={"org": w["org"], "ns": w["trunk"]},
    ).named_results()
    assert row == {"body_excerpt": "Fixes #3.\n\n\n", "linked_issues": [3]}


@pytest.mark.asyncio
async def test_a_link_written_after_its_pr_was_ingested_resolves_on_the_next_pass(
    widgets: dict[str, Any],
) -> None:
    w = widgets
    late_run = f"run-late-{uuid.uuid4().hex[:8]}"
    await _begin(w, late_run, "feat/z")
    await _ingest(
        w, {"pr_number": 30, "merged_at": _ago(1).replace(tzinfo=None), "head_ref": "feat/z"}
    )
    first = await _pass(w)
    assert (first.links_resolved, first.links_pending) == (0, 0)
    late = _sha()
    assert await _report(w, late_run, {"sha": late, "committed_at": _ago(3).isoformat()}) == 1
    code = await _code(w, late_run)
    assert [(p.sha, p.cause) for p in code.pending] == [(late, "not_merged")]
    second = await _pass(w)
    assert (second.links_resolved, second.links_pending) == (1, 0)
    code = await _code(w, late_run)
    assert [(c.sha, c.pr_number, c.source) for c in code.commits] == [(late, 30, "branch")]


@pytest.mark.asyncio
async def test_a_runs_named_pr_takes_none_of_its_commits_made_after_it_merged(
    widgets: dict[str, Any],
) -> None:
    """The run names #40 on feat/w, #40 squash merges, and the run goes on committing on a
    branch re-created with the same name: the later commit stays pending at the report
    and the pass links it to the next PR merged from the branch, #41."""
    w = widgets
    run_id = f"run-reuse-{uuid.uuid4().hex[:8]}"
    await _begin(w, run_id, "feat/w")
    early, late = _sha(), _sha()
    assert (
        await _report(w, run_id, {"sha": early, "committed_at": _ago(6).isoformat()}, pr_number=40)
        == 1
    )
    await _ingest(
        w, {"pr_number": 40, "merged_at": _ago(4).replace(tzinfo=None), "head_ref": "feat/w"}
    )
    assert await _report(w, run_id, {"sha": late, "committed_at": _ago(2).isoformat()}) == 1
    code = await _code(w, run_id)
    assert {(c.sha, c.state, c.pr_number) for c in code.commits} == {
        (early, "linked", 40),
        (late, "pending", 0),
    }
    await _ingest(
        w, {"pr_number": 41, "merged_at": _ago(1).replace(tzinfo=None), "head_ref": "feat/w"}
    )
    result = await _pass(w)
    assert (result.links_resolved, result.links_pending) == (1, 0)
    code = await _code(w, run_id)
    assert {(c.sha, c.pr_number, c.source) for c in code.commits} == {
        (early, 40, "explicit"),
        (late, 41, "branch"),
    }
