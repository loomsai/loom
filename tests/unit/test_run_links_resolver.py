"""`run_links.resolve_pending`: the PR history worker's pass over a repository's pending
run commits, its cursor, its writes and its failure."""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app import run_links
from server.code.store import run_links as store
from server.tasks.store.runs import RunSession
from server.workers.pass_context import PassStopped
from tests.unit.ch_fake import RecordingCH

T0 = datetime(2030, 3, 1, 12, 0, 0)
A, B, C, M, TIP = "a" * 40, "b" * 40, "c" * 40, "e" * 40, "f" * 40
CFG = SimpleNamespace(
    org="o",
    namespace="code-acme",
    repo="acme/widgets",
    git_remote="https://github.com/acme/widgets",
    git_branch="main",
    label="acme/widgets",
)


def _pending(sha: str, branch: str = "feat/x", run_id: str = "r1", **over: Any) -> dict[str, Any]:
    return {
        "namespace": "ns",
        "run_id": run_id,
        "sha": sha,
        "branch": branch,
        "committed_at": T0,
        "recorded_at": T0 + timedelta(minutes=1),
        "agent": "claude",
        "user_id": "-",
        "session_id": "s1",
        "actor": "human:ana@x.io",
        "client": "claude-code",
        "presence": "on",
        "repo_name": "acme/widgets",
        "subject": "Add x",
        **over,
    }


def _session(ns: str) -> RunSession:
    return RunSession(
        namespace=ns,
        session_id="s1",
        started_at=T0,
        completed_at=None,
        agent="claude",
        user_id="-",
    )


def _merged(pr: int, branch: str, at: datetime, sha: str = "") -> dict[str, Any]:
    """A PR history row as `pr_merges` answers it."""
    return {"pr_number": pr, "head_ref": branch, "merged_at": at, "merge_commit_sha": sha}


def _on_disk(
    monkeypatch: pytest.MonkeyPatch,
    *,
    pulls: dict[int, str] | None = None,
    chain: list[tuple[str, int]] | None = None,
    log: str = "",
    tip: str = TIP,
) -> list[tuple[str, ...]]:
    """A mirror with `pulls` as its pull heads, `tip` as its trunk branch's tip ('' for a
    mirror without the branch), `chain` as the trunk's first-parent commits and times, and
    `log` as what `git log` answers; returns the git calls."""
    from server.code.app.index import gitrepo, mirrors

    async def on_disk(cfg: Any) -> str:
        return "/mirror"

    async def local_pulls(git_dir: str) -> dict[int, str]:
        return pulls or {}

    async def branch_tip(git_dir: str, branch: str) -> str:
        return tip

    async def first_parent(git_dir: str, sha: str, limit: int) -> list[tuple[str, int]]:
        assert sha == tip
        return chain or []

    calls: list[tuple[str, ...]] = []

    async def run(git_dir: str, *args: str, timeout_s: float | None = None) -> str:
        calls.append(args)
        if not tip:  # git log of a branch the mirror lacks exits 128
            raise gitrepo.GitError("unknown revision", returncode=128)
        return log

    monkeypatch.setattr(mirrors, "dir_on_disk", on_disk)
    monkeypatch.setattr(gitrepo, "local_pull_heads", local_pulls)
    monkeypatch.setattr(gitrepo, "branch_tip", branch_tip)
    monkeypatch.setattr(gitrepo, "first_parent_times", first_parent)
    monkeypatch.setattr(gitrepo, "run", run)
    return calls


def _landed(pr: int, *run_ids: str) -> str:
    """A `git log` record of the trunk commit that landed `pr`, naming `run_ids`."""
    trailers = "".join(f"Loom-Run: {rid}\n" for rid in run_ids)
    return f"{'e' * 40}\x00Land it (#{pr})\x00Body\n\n{trailers}\x1e"


class FakeRepo:
    """The CodeRepo readers the resolver calls, and its state rows."""

    def __init__(
        self,
        *,
        cursor: str = "",
        by_branch: list[dict[str, Any]] | None = None,
        by_head: dict[str, set[int]] | None = None,
        merges: list[dict[str, Any]] | None = None,
        fail: Exception | None = None,
    ) -> None:
        self.state = {run_links.CURSOR_KEY: cursor}
        self.sets: list[str] = []
        self.by_branch = by_branch or []
        self.by_head = by_head or {}
        self.merges = merges or []
        self.fail = fail

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.state.get(key, "")

    async def set_state(self, org: str, ns: str, key: str, value: str, detail: str = "") -> None:
        self.state[key] = value
        self.sets.append(value)

    async def prs_by_head_refs(
        self, org: str, ns: str, branches: list[str], since: datetime
    ) -> list[dict[str, Any]]:
        if self.fail is not None:
            raise self.fail
        return [b for b in self.by_branch if b["branch_key"] in branches]

    async def prs_by_head_sha(self, org: str, ns: str, shas: list[str]) -> dict[str, set[int]]:
        return {s: n for s, n in self.by_head.items() if s in shas}

    async def pr_merges(
        self, org: str, ns: str, *, prs: list[int], shas: list[str]
    ) -> list[dict[str, Any]]:
        return [m for m in self.merges if m["pr_number"] in prs or m["merge_commit_sha"] in shas]


def _result() -> SimpleNamespace:
    return SimpleNamespace(errors=[], links_resolved=0, links_pending=0, trailers_ambiguous=0)


def _ch(
    monkeypatch: pytest.MonkeyPatch,
    pending: list[list[dict[str, Any]]],
    markers: list[dict[str, Any]] | None = None,
    spaces: dict[str, list[str]] | None = None,
) -> RecordingCH:
    """`spaces`: the namespaces each run id was begun in; any other id in `ns` alone."""
    pages = iter(pending)
    ch = (
        RecordingCH()
        .on("WHERE state = 'pending'", lambda sql, params: next(pages))
        .on("AND sha = '' AND state = 'linked'", markers or [])
    )
    monkeypatch.setattr(run_links, "trunk_namespace_of", lambda org, ns: CFG.namespace)

    async def run_sessions(org: str, run_id: str) -> list[RunSession]:
        return [_session(n) for n in (spaces or {}).get(run_id, ["ns"])]

    monkeypatch.setattr(run_links, "run_sessions", run_sessions)

    async def no_mirror(cfg: Any) -> str:
        return ""

    monkeypatch.setattr("server.code.app.index.mirrors.dir_on_disk", no_mirror)
    resolved: list[str] = []
    monkeypatch.setattr(
        run_links.metrics, "record_run_link_resolved", lambda *, source: resolved.append(source)
    )
    ch.resolved = resolved  # type: ignore[attr-defined]
    return ch.install(monkeypatch, "server.code.app.run_links")


def _keys(rows: list[dict[str, Any]]) -> list[tuple[int, str, str, str]]:
    return [(r["pr_number"], r["sha"], r["state"], r["source"]) for r in rows]


@pytest.mark.asyncio
async def test_a_branch_match_links_the_commit_then_moves_its_pending_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    merged = T0 + timedelta(hours=3)
    ch = _ch(monkeypatch, [[_pending(A), _pending(B, branch="nowhere")]])
    repo = FakeRepo(
        by_branch=[{"pr_number": 8, "branch_key": "feat/x", "merged_at": merged}],
        merges=[_merged(8, "feat/x", merged, M)],
    )
    result = _result()
    await run_links.resolve_pending(CFG, repo, result)
    rows = ch.inserted("code_run_links")
    assert _keys(rows) == [(8, A, "linked", "branch"), (0, A, "moved", "")]
    linked, moved = rows
    assert linked["recorded_at"] == moved["recorded_at"] == T0 + timedelta(minutes=1)
    assert (linked["merged"], linked["merge_sha"], linked["merged_at"]) == (True, M, merged)
    assert linked["source_class"] == "derived" and linked["resolved_at"] is not None
    assert (linked["actor"], linked["presence"], linked["subject"]) == (
        "human:ana@x.io",
        "on",
        "Add x",
    )
    assert (result.links_resolved, result.links_pending, result.errors) == (1, 1, [])
    assert ch.resolved == ["branch"]  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_an_explicit_marker_of_the_run_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    markers = [
        {"pr_number": 5, "namespace": "ns", "run_id": "r1", "branch": "", "source": "explicit"}
    ]
    ch = _ch(monkeypatch, [[_pending(A)]], markers)
    repo = FakeRepo(by_branch=[{"pr_number": 8, "branch_key": "feat/x", "merged_at": T0}])
    await run_links.resolve_pending(CFG, repo, _result())
    assert _keys(ch.inserted("code_run_links"))[0] == (5, A, "linked", "explicit")


@pytest.mark.asyncio
async def test_an_explicit_marker_on_a_pr_merged_before_the_commit_takes_none_of_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """r1 named #5 on feat/x, #5 merged an hour before r1's commit on a branch re-created
    with the same name: the PR history's merge time leaves the commit to the next PR
    merged from the branch."""
    markers = [
        {
            "pr_number": 5,
            "namespace": "ns",
            "run_id": "r1",
            "branch": "feat/x",
            "source": "explicit",
        }
    ]
    ch = _ch(monkeypatch, [[_pending(A)]], markers)
    before, after = T0 - timedelta(hours=1), T0 + timedelta(hours=2)
    repo = FakeRepo(
        by_branch=[
            {"pr_number": 5, "branch_key": "feat/x", "merged_at": before},
            {"pr_number": 8, "branch_key": "feat/x", "merged_at": after},
        ],
        merges=[_merged(5, "feat/x", before), _merged(8, "feat/x", after)],
    )
    await run_links.resolve_pending(CFG, repo, _result())
    assert _keys(ch.inserted("code_run_links"))[0] == (8, A, "linked", "branch")


@pytest.mark.asyncio
async def test_the_mirror_gives_pull_heads_trailers_and_direct_pushes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _ch(
        monkeypatch,
        [[_pending(A, branch=""), _pending(B, branch="main"), _pending(C, run_id="r9")]],
    )
    log = _on_disk(
        monkeypatch,
        pulls={31: A.upper()},
        chain=[(B, int((T0 + timedelta(hours=1)).timestamp())), (M, 0)],
        log=_landed(40, "r9"),
    )
    repo = FakeRepo(merges=[_merged(40, "feat/x", T0 + timedelta(hours=2), M)])
    await run_links.resolve_pending(CFG, repo, _result())
    rows = ch.inserted("code_run_links")
    assert sorted(_keys(rows)) == sorted(
        [
            (31, A, "linked", "sha"),
            (0, A, "moved", ""),
            (0, B, "direct", "direct"),
            (40, C, "linked", "trailer"),
            (0, C, "moved", ""),
        ]
    )
    (args,) = log
    assert args[:2] == ("log", "--first-parent") and args[-2:] == (TIP, "--")


@pytest.mark.asyncio
async def test_a_mirror_without_the_trunk_branch_still_resolves_by_branch_and_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The mirror lacks the trunk branch: no trunk commit is read, so no commit resolves
    as a direct push or by a trunk trailer, and the rules that read the PR history and the
    pull heads still decide."""
    ch = _ch(monkeypatch, [[_pending(A), _pending(B, branch=""), _pending(C, branch="main")]])
    log = _on_disk(monkeypatch, pulls={31: B}, tip="")
    merged = T0 + timedelta(hours=3)
    repo = FakeRepo(by_branch=[{"pr_number": 8, "branch_key": "feat/x", "merged_at": merged}])
    result = _result()
    await run_links.resolve_pending(CFG, repo, result)
    assert sorted(k for k in _keys(ch.inserted("code_run_links")) if k[2] != "moved") == [
        (8, A, "linked", "branch"),
        (31, B, "linked", "sha"),
    ]
    assert (result.links_resolved, result.links_pending, result.errors) == (2, 1, [])
    assert log == []


@pytest.mark.asyncio
async def test_a_runs_merged_pr_never_takes_its_later_commits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run r1's PR #10 from feat/a squash merged at T0; its trunk commit carries r1's
    trailer, as every commit of the run does. r1's later commits on another branch, on the
    trunk and at a PR's head resolve by branch, as a direct push and by head; only its
    commit made on feat/a before the merge resolves to #10."""
    later, d = T0 + timedelta(hours=1), "d" * 40
    ch = _ch(
        monkeypatch,
        [
            [
                _pending(A, branch="feat/b", committed_at=later),
                _pending(B, branch="main", committed_at=later),
                _pending(C, branch="feat/c", committed_at=later),
                _pending(d, branch="feat/a", committed_at=T0 - timedelta(hours=1)),
            ]
        ],
    )
    _on_disk(monkeypatch, chain=[(B, int(later.timestamp()))], log=_landed(10, "r1"))
    merged = T0 + timedelta(hours=2)
    repo = FakeRepo(
        by_branch=[{"pr_number": 11, "branch_key": "feat/b", "merged_at": merged}],
        by_head={C: {12}},
        merges=[_merged(10, "feat/a", T0, M), _merged(11, "feat/b", merged)],
    )
    result = _result()
    await run_links.resolve_pending(CFG, repo, result)
    assert sorted(k for k in _keys(ch.inserted("code_run_links")) if k[2] != "moved") == [
        (0, B, "direct", "direct"),
        (10, d, "linked", "trailer"),
        (11, A, "linked", "branch"),
        (12, C, "linked", "sha"),
    ]
    assert (result.links_resolved, result.links_pending, result.trailers_ambiguous) == (4, 0, 0)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("spaces", "merges", "ambiguous"),
    [
        ({"r1": ["ns", "ns-b"]}, [_merged(40, "feat/x", T0 + timedelta(hours=2))], 1),
        ({}, [], 0),  # the PR history does not hold the PR yet
    ],
)
async def test_a_trunk_trailer_counts_only_for_one_namespaces_run_on_a_known_pr(
    monkeypatch: pytest.MonkeyPatch,
    spaces: dict[str, list[str]],
    merges: list[dict[str, Any]],
    ambiguous: int,
) -> None:
    """A run id two namespaces hold (an SDK run's fixed id) names neither run; a PR the
    history lacks has no branch or merge time to check, and waits for a later pass."""
    ch = _ch(monkeypatch, [[_pending(A)]], spaces=spaces)
    _on_disk(monkeypatch, log=_landed(40, "r1"))
    result = _result()
    await run_links.resolve_pending(CFG, FakeRepo(merges=merges), result)
    assert ch.inserted("code_run_links") == []
    assert (result.links_pending, result.trailers_ambiguous) == (1, ambiguous)


@pytest.mark.asyncio
async def test_the_cursor_moves_after_a_full_page_and_resets_after_a_short_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(store, "PENDING_BATCH", 2)
    first = [_pending(A), _pending(B)]
    ch = _ch(monkeypatch, [first, [_pending(C)]])
    repo = FakeRepo()
    await run_links.resolve_pending(CFG, repo, _result())
    at, ns, run_id, sha = json.loads(repo.state[run_links.CURSOR_KEY])
    assert (ns, run_id, sha) == ("ns", "r1", B) and at.startswith("2030-03-01T12:01:00")
    await run_links.resolve_pending(CFG, repo, _result())
    second = ch.statements("WHERE state = 'pending'")[1]
    assert (second.params["after_ns"], second.params["after_run"], second.params["after_sha"]) == (
        "ns",
        "r1",
        B,
    )
    assert second.params["after_at"] == T0 + timedelta(minutes=1)
    assert repo.state[run_links.CURSOR_KEY] == "" and len(repo.sets) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("raw", ["not json", '["yesterday", "ns", "r1", "a"]', "[1, 2]", "7"])
async def test_an_unreadable_cursor_starts_the_scan_over(
    monkeypatch: pytest.MonkeyPatch, raw: str
) -> None:
    ch = _ch(monkeypatch, [[]])
    repo = FakeRepo(cursor=raw)
    await run_links.resolve_pending(CFG, repo, _result())
    (scan,) = ch.statements("WHERE state = 'pending'")
    assert scan.params["after_at"] == datetime(1970, 1, 1)
    assert repo.state[run_links.CURSOR_KEY] == ""


@pytest.mark.asyncio
async def test_the_stop_is_checked_before_the_write(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _ch(monkeypatch, [[_pending(A)]])

    def stop() -> None:
        raise PassStopped

    monkeypatch.setattr(run_links.pass_context, "check_stop", stop)
    repo = FakeRepo(by_branch=[{"pr_number": 8, "branch_key": "feat/x", "merged_at": T0}])
    with pytest.raises(PassStopped):
        await run_links.resolve_pending(CFG, repo, _result())
    assert ch.inserted("code_run_links") == []


@pytest.mark.asyncio
async def test_two_overlapping_passes_write_the_same_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    page = [_pending(A), _pending(B, branch="main")]
    ch = _ch(monkeypatch, [page, page])
    repo = FakeRepo(by_branch=[{"pr_number": 8, "branch_key": "feat/x", "merged_at": T0}])
    await run_links.resolve_pending(CFG, repo, _result())
    await run_links.resolve_pending(CFG, repo, _result())
    rows = ch.inserted("code_run_links")
    half = len(rows) // 2
    strip = ("version", "resolved_at")
    assert [{k: v for k, v in r.items() if k not in strip} for r in rows[:half]] == [
        {k: v for k, v in r.items() if k not in strip} for r in rows[half:]
    ]


@pytest.mark.asyncio
async def test_a_failure_leaves_the_links_pending_and_is_the_passs_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ch = _ch(monkeypatch, [[_pending(A)]])
    result = _result()
    with caplog.at_level(logging.WARNING, logger=run_links.logger.name):
        await run_links.resolve_pending(CFG, FakeRepo(fail=RuntimeError("ledger down")), result)
    assert ch.inserted("code_run_links") == []
    # The pass's error names the failure's class; its text, which may name a host or a
    # statement, goes to the log alone.
    assert result.errors == [f"{CFG.label} run links: RuntimeError"]
    assert "ledger down" in caplog.text
    assert (result.links_resolved, result.links_pending) == (0, 0)


@pytest.mark.asyncio
async def test_only_the_trunk_entry_resolves(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _ch(monkeypatch, [[_pending(A)]])
    monkeypatch.setattr(run_links, "trunk_namespace_of", lambda org, ns: "code-acme-trunk")
    await run_links.resolve_pending(CFG, FakeRepo(), _result())
    assert ch.calls == []
