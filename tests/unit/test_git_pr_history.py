"""Merged-PR history from the mirror's first-parent git history.

An entry on a self-hosted server Loom reads no PR API from (GitHub Enterprise, Gitea,
Bitbucket Server) fills `code_pr_history` from the numbers the server writes into the
commits it lands, up to the indexed head. The parser is pure; the reader
runs real git on a throwaway repository. CH-free.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

from server.code.domain.index.git_history import merged_change, parse_list, parse_numstat
from server.code.domain.index.remote import pr_web_url
from server.memory.app.pr_block import _forge
from tests.unit.code_fixtures import repo_config
from tests.unit.git_repo import git

REMOTE = "https://git.example.org/acme/widgets.git"
GITLAB = "https://gitlab.com/acme/w.git"
SINCE = datetime(2025, 1, 1)


# ---- which commits name a merged pull request ----------------------------------------


@pytest.mark.parametrize(
    ("subject", "body", "want"),
    [
        (
            "Merge pull request #12 from acme/feat-x",
            "Add the x option\n\nIt does y.",
            (12, "Add the x option", "It does y."),
        ),
        (
            "Merge pull request 'Fix the parser' (#31) from fix into main",
            "",
            (31, "Fix the parser", ""),
        ),
        (
            "Pull request #9: Speed up z",
            "Merge in PROJ/widgets from feature/z to main",
            (9, "Speed up z", "Merge in PROJ/widgets from feature/z to main"),
        ),
        (
            "Merge pull request #7 in PROJ/widgets from feature/y to main",
            "* commit 'abc'",
            (7, "Merge pull request #7 in PROJ/widgets from feature/y to main", "* commit 'abc'"),
        ),
        ('Revert "Add w (#5)" (#6)', "body", (6, 'Revert "Add w (#5)"', "body")),
        # A squash titled with a merge subject, as a backport's, is the squash.
        ("Merge pull request #12 from a/b (#60)", "", (60, "Merge pull request #12 from a/b", "")),
        # A direct push, a commit that only mentions a number, a GitLab merge.
        ("Fix #41: the crash", "", None),
        ("Bump the version", "", None),
        ("Bump the version (#0)", "", None),
        ("Merge branch 'feat' into 'main'", "See merge request acme/widgets!19", None),
    ],
)
def test_merged_change_reads_each_servers_message(
    subject: str, body: str, want: tuple[int, str, str] | None
) -> None:
    assert merged_change(subject, body) == want


def test_blame_reads_the_same_forms() -> None:
    from server.code.domain.index.blame_range import landed_pr_of, pr_number_of

    gitea = "Merge pull request 'Fix #5: crash on save' (#31) from fix-5 into main"
    assert pr_number_of(gitea) == landed_pr_of(gitea) == 31
    assert pr_number_of("Pull request #9: Speed up z") == landed_pr_of("Pull request #9: x") == 9
    assert pr_number_of("Merge pull request #12 from a/b") == pr_number_of("Add x (#12)") == 12
    assert pr_number_of("Fix #41: the crash") == 41 and landed_pr_of("Fix #41: the crash") == 0
    revert = 'Revert "Merge pull request #12 from a/b" (#15)'
    assert pr_number_of(revert) == landed_pr_of(revert) == 15
    backport = "Merge pull request #12 from a/b (#60)"
    assert pr_number_of(backport) == landed_pr_of(backport) == 60


def test_a_separator_in_a_message_stays_in_it() -> None:
    (commit,) = parse_list(
        "aaa\x1fp1 p2\x1f1700000000\x1fAna\x1fAdd x (#3)\x1fone\x1ftwo\x1ethree\x00"
        "broken\x1frecord\x00"
    )
    assert (commit.sha, commit.parents, commit.at, commit.author) == (
        "aaa",
        ("p1", "p2"),
        1700000000,
        "Ana",
    )
    assert (commit.subject, commit.body) == ("Add x (#3)", "one\x1ftwo\x1ethree")
    numstat = "\x1eaaa\x00\n3\t1\tsrc/x\ty.py\x00-\t-\tlogo.png\x00\x1ebbb\x00"
    assert parse_numstat(numstat) == {
        "aaa": (["src/x\ty.py", "logo.png"], 3, 1),
        "bbb": ([], 0, 0),
    }


# ---- choosing the source and linking to it -------------------------------------------


def test_an_entry_reads_its_git_history_only_when_it_says_so() -> None:
    assert repo_config(git_remote=REMOTE, forge="git").pr_source == "git"
    assert repo_config(git_remote="git@git.example.org:acme/w.git", forge="git").pr_source == "git"
    # The remote does not say whether the server's `#N` names a pull request.
    assert repo_config(git_remote=REMOTE).pr_source == ""
    assert repo_config(git_remote=REMOTE, forge="git", indexer="external").pr_source == ""
    assert repo_config(repo="acme/widgets", forge="git").pr_source == "github"
    # On GitLab and Bitbucket `#N` names an issue, whatever the entry says, under any alias.
    for remote in (GITLAB, "git@altssh.gitlab.com:acme/w.git", "https://www.bitbucket.org/a/w"):
        assert repo_config(git_remote=remote, forge="git").pr_source == "", remote


def test_a_forge_entry_off_github_never_inherits_the_deployment_github_token(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    from server.code.domain.index import repos
    from server.settings import settings

    monkeypatch.setattr(settings, "code_github_token", "deploy-token")
    entry = {"org": "o", "repo": "git.example.org/acme/widgets", "git_remote": REMOTE}
    entries = [
        {**entry, "namespace": "code-a", "forge": "git"},
        {**entry, "namespace": "code-b", "forge": "git", "github_token": "host-token"},
        {**entry, "namespace": "code-c"},
        # On github.com `forge: git` is ignored: the entry reads GitHub's API.
        {"org": "o", "namespace": "code-d", "repo": "acme/other", "forge": "git"},
        # A remote that does not parse leaves `repo` to name a GitHub slug: the token
        # still never goes to the host the remote names.
        {
            "org": "o",
            "namespace": "code-e",
            "repo": "proj/gadgets",
            "forge": "git",
            "git_remote": "https://jdoe@bitbucket.example.com/scm/proj/gadgets.git",
        },
        # An alias of github.com reads no history and no API: nothing needs the token.
        {
            "org": "o",
            "namespace": "code-f",
            "repo": "acme/w",
            "forge": "git",
            "git_remote": "ssh://git@ssh.github.com:443/acme/w.git",
        },
    ]
    monkeypatch.setattr(settings, "code_repos_json", json.dumps(entries))
    cfgs = repos.configured_repos()
    tokens = [c.github_token for c in cfgs]
    assert tokens == ["", "host-token", "deploy-token", "deploy-token", "", ""]
    assert cfgs[3].pr_source == "github"


def test_a_git_history_entry_names_no_forge_and_no_link() -> None:
    readable: Any = SimpleNamespace(cfg=repo_config(git_remote=REMOTE, forge="git"))
    assert _forge(readable, "") == ""
    assert pr_web_url("git.example.org/acme/widgets", 2, git_remote=REMOTE, pr_source="") == ""
    # The link follows where the history is read: none from git, GitHub's from its API.
    ghe = repo_config(repo="acme/widgets", git_remote=REMOTE, forge="git")
    github = repo_config(repo="acme/widgets", forge="git")
    assert pr_web_url(ghe.repo, 2, git_remote=ghe.git_remote, pr_source=ghe.pr_source) == ""
    assert pr_web_url(github.repo, 2, git_remote=github.git_remote, pr_source=github.pr_source) == (
        "https://github.com/acme/widgets/pull/2"
    )


# ---- reading the mirror --------------------------------------------------------------


def _commit(
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
    path: str,
    day: str,
    *,
    branch: str = "",
    author: str = "Ana",
) -> str:
    """A commit of `path` on `day`, on main, or by `author` on `branch` and merged into
    main with `message`."""
    for var in ("GIT_COMMITTER_DATE", "GIT_AUTHOR_DATE"):
        monkeypatch.setenv(var, f"{day}T00:00:00+00:00")
    if branch:
        git(work, "checkout", "-q", "-b", branch)
    (work / path).parent.mkdir(parents=True, exist_ok=True)
    (work / path).write_text(f"{path}\n")
    git(work, "add", path)
    git(
        work,
        "commit",
        "-q",
        f"--author={author} <a@example.org>",
        "-m",
        path if branch else message,
    )
    if branch:
        git(work, "checkout", "-q", "main")
        git(work, "merge", "-q", "--no-ff", branch, "-m", message)
    return git(work, "rev-parse", "HEAD").strip()


def _init(work: Path) -> Path:
    work.mkdir()
    git(work, "init", "-q", "-b", "main")
    return work


@pytest.fixture
def mirror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, dict[str, str]]:
    work = _init(tmp_path / "w")

    def commit(message: str, path: str, day: str, **kw: str) -> str:
        return _commit(work, monkeypatch, message, path, day, **kw)

    shas = {
        "old": commit("Old change (#1)", "a.py", "2020-01-01"),
        "direct": commit("Direct push", "b.py", "2026-01-02"),
        "merge": commit(
            "Merge pull request #12 from bo/feat\n\nAdd feat\n\nDetails.",
            "src/feat.py",
            "2026-01-03",
            branch="feat",
            author="Bo",
        ),
        "squash": commit("Fix the crash (#41)", "c.py", "2026-01-04"),
        "again": commit("Fix the crash again (#41)", "c2.py", "2026-01-05"),
        "late": commit("Late (#50)", "late.py", "2026-01-06"),
    }
    return work / ".git", shas


def _cfg(git_dir: Path, **kw: Any) -> Any:
    fields = {"git_remote": REMOTE, "git_dir": str(git_dir), "git_branch": "main", "forge": "git"}
    return repo_config(**{**fields, **kw})


def _repo(state: dict[str, str], held: dict[int, str] | None = None) -> AsyncMock:
    repo = AsyncMock()
    repo.get_state.side_effect = lambda org, ns, key: state.get(f"{ns}:{key}", "")
    repo.set_state.side_effect = lambda org, ns, key, value: state.__setitem__(f"{ns}:{key}", value)
    repo.merge_commits_of.return_value = held or {}
    repo.gh_item_titles.return_value = {}
    return repo


async def _prs(cfg: Any, repo: Any, head: str, last: str = "") -> list[Any]:
    from server.code.workers import pr_history as w

    on_trunk = await w._trunk_chain(cfg, cfg.git_dir)
    assert on_trunk is not None
    changes = await w.git_changes(cfg.git_dir, head=head, last=last, since=SINCE, on_trunk=on_trunk)
    return [pr async for batch in w.git_merged_prs(cfg, repo, cfg.git_dir, changes) for pr in batch]


@contextmanager
def _worker_at(now: datetime) -> Iterator[None]:
    """The worker's clock at `now`, with no run trailers to record."""
    from server.code.workers import pr_history as w

    marks = AsyncMock(return_value=w.run_links.TrailerMarks())
    with (
        patch.object(w, "naive_utc_now", return_value=now),
        patch.object(w.run_links, "record_trailers", marks),
    ):
        yield


@pytest.mark.asyncio
async def test_git_history_reads_the_window_up_to_the_indexed_head(
    mirror: tuple[Path, dict[str, str]],
) -> None:
    git_dir, shas = mirror
    cfg = _cfg(git_dir)
    prs = await _prs(cfg, _repo({}), shas["again"])
    # The direct push names nothing, the 2020 change is before the window, #50 is past
    # the indexed head, and #41 is the first commit that names it.
    assert [p.number for p in prs] == [12, 41]
    merge, squash = prs
    assert (merge.title, merge.body, merge.author, merge.labels) == (
        "Add feat",
        "Details.",
        "Bo",
        [],
    )
    assert (merge.files, merge.additions, merge.deletions) == (["src/feat.py"], 1, 0)
    assert (merge.merge_commit_sha, merge.target_branch) == (shas["merge"], "main")
    assert merge.merged_at == merge.updated_at == datetime(2026, 1, 3)
    assert (squash.merge_commit_sha, squash.title, squash.author, squash.files) == (
        shas["squash"],
        "Fix the crash",
        "Ana",
        ["c.py"],
    )
    # A number the ledger holds is not read again.
    assert [p.number for p in await _prs(cfg, _repo({}, {41: "x"}), shas["again"])] == [12]


@pytest.mark.asyncio
async def test_a_cursor_the_head_lost_reads_the_window_and_a_first_pass_is_capped(
    mirror: tuple[Path, dict[str, str]],
) -> None:
    from server.code.workers import pr_history as w

    git_dir, shas = mirror
    cfg, work = _cfg(git_dir), git_dir.parent
    # A force-push leaves the cursor off the branch: the window is read again.
    git(work, "checkout", "-q", "-b", "gone", shas["direct"])
    (work / "gone.py").write_text("gone\n")
    git(work, "add", "gone.py")
    git(work, "commit", "-q", "-m", "Gone (#99)")
    lost = git(work, "rev-parse", "HEAD").strip()
    assert [p.number for p in await _prs(cfg, _repo({}), shas["late"], lost)] == [12, 41, 50]
    # The cursor on the branch: only what came after it.
    assert [p.number for p in await _prs(cfg, _repo({}), shas["late"], shas["again"])] == [50]
    with patch.object(w, "_GIT_LIST_MAX", 2):
        assert [p.number for p in await _prs(cfg, _repo({}), shas["late"])] == [41, 50]


@pytest.mark.asyncio
async def test_a_pass_cut_short_keeps_its_cursor_and_its_written_rows(
    mirror: tuple[Path, dict[str, str]],
) -> None:
    from server.code.workers import pr_history as w
    from server.workers.pass_context import PassStopped

    git_dir, shas = mirror
    cfg = _cfg(git_dir)
    ns = cfg.namespace
    state = {f"{ns}:git_head": shas["late"]}
    repo = _repo(state)
    stops = iter([None, PassStopped()])

    def check_stop() -> None:
        if (stop := next(stops)) is not None:
            raise stop

    with (
        _worker_at(datetime(2026, 2, 1)),
        patch.object(w, "_GIT_BATCH", 1),
        patch.object(w.pass_context, "check_stop", check_stop),
        pytest.raises(PassStopped),
    ):
        await w.sync_git(cfg, repo, w.CodePrHistoryResult())
    ((_, rows),) = [c.args for c in repo.insert_rows.call_args_list]
    assert [r["pr_number"] for r in rows] == [12] and f"{ns}:pr_git_head" not in state


@pytest.mark.asyncio
async def test_the_worker_reads_from_its_cursor_and_moves_it(
    mirror: tuple[Path, dict[str, str]],
) -> None:
    from server.code.workers import pr_history as w

    git_dir, shas = mirror
    cfg = _cfg(git_dir)
    ns = cfg.namespace
    state = {f"{ns}:git_head": shas["direct"]}
    repo = _repo(state)
    with _worker_at(datetime(2026, 2, 1)), patch.object(w, "_GIT_BATCH", 2):
        # Nothing in the window names a PR: no rows, and the cursor still moves.
        await w.sync_git(cfg, repo, w.CodePrHistoryResult())
        assert not repo.insert_rows.called and state[f"{ns}:pr_git_head"] == shas["direct"]
        state[f"{ns}:git_head"] = shas["late"]
        await w.sync_git(cfg, repo, result := w.CodePrHistoryResult())
        # At the cursor: nothing to read.
        await w.sync_git(cfg, repo, w.CodePrHistoryResult())
    # The held numbers are read a batch at a time, never the whole window in one query.
    assert [c.args[2] for c in repo.merge_commits_of.call_args_list] == [[12, 41], [50]]
    assert {c.args[0] for c in repo.insert_rows.call_args_list} == {"code_pr_history"}
    rows = [r for c in repo.insert_rows.call_args_list for r in c.args[1]]
    assert result.prs_upserted == 3 and [r["pr_number"] for r in rows] == [12, 41, 50]
    late = next(r for r in rows if r["pr_number"] == 50)
    assert {k: v for k, v in late.items() if k not in ("created_at", "version")} == {
        "org": cfg.org,
        "namespace": ns,
        "pr_number": 50,
        "title": "Late",
        "body_excerpt": "",
        "author": "Ana",
        "labels": [],
        "files": ["late.py"],
        "assignees": [],
        "additions": 1,
        "deletions": 0,
        "merge_commit_sha": shas["late"],
        "merged_at": datetime(2026, 1, 6),
        # Unknown, as the column's default: the column is not Nullable, so None fails the insert.
        "opened_at": datetime(1970, 1, 1),
        "lexemes": "late",
        "linked_issues": [],
        "target_branch": "main",
        "head_ref": "",  # a merge read from git ends no branch-scoped memory
        "tombstoned_at": None,
    }
    assert state[f"{ns}:pr_git_head"] == result.cursor == shas["late"]


@pytest.mark.asyncio
async def test_a_release_branch_leaves_out_its_trunks_history(
    mirror: tuple[Path, dict[str, str]],
) -> None:
    from server.code.workers import pr_history as w

    git_dir, shas = mirror
    work = git_dir.parent
    git(work, "checkout", "-q", "-b", "release-1", shas["squash"])
    (work / "fix.py").write_text("fix\n")
    git(work, "add", "fix.py")
    git(work, "commit", "-q", "-m", "Backport the fix (#60)")
    head = git(work, "rev-parse", "HEAD").strip()
    trunk, release = _cfg(git_dir), _cfg(git_dir, namespace="code-r", git_branch="release-1")
    entries = "server.code.domain.index.repos.configured_repos"
    with patch(entries, return_value=[trunk, release]):
        assert [p.number for p in await _prs(release, _repo({}), head)] == [60]
        # Trunk merges the release branch back: the backport is still the branch's own.
        git(work, "checkout", "-q", "main")
        git(work, "merge", "-q", "--no-ff", "release-1", "-m", "Merge release-1 back")
        assert [p.number for p in await _prs(release, _repo({}), head)] == [60]
    # A trunk whose branch the mirror has not fetched yet: the branch waits, cursor kept.
    state = {"code-r:git_head": head}
    repo = _repo(state)
    with (
        patch(entries, return_value=[_cfg(git_dir, git_branch="master"), release]),
        _worker_at(datetime(2026, 2, 1)),
    ):
        assert not await w.sync_git(release, repo, result := w.CodePrHistoryResult())
    assert not repo.insert_rows.called and "code-r:pr_git_head" not in state
    assert (
        result.note == f"{release.label}: PR history not read: the mirror has no trunk branch yet"
    )
    # A trunk another Loom indexes is never fetched here: the branch does not wait for it,
    # and its history from before the cut counts as its own.
    external = _cfg(git_dir, git_branch="master", indexer="external")
    repo = _repo({"code-r:git_head": head})
    with patch(entries, return_value=[external, release]), _worker_at(datetime(2026, 2, 1)):
        assert await w.sync_git(release, repo, w.CodePrHistoryResult())
    rows = [r for c in repo.insert_rows.call_args_list for r in c.args[1]]
    assert sorted(r["pr_number"] for r in rows) == [12, 41, 60]


@pytest.mark.asyncio
async def test_the_pass_reads_a_git_history_entry_and_nothing_from_a_forge() -> None:
    from server.code.workers import pr_history as w

    cfg = repo_config(git_remote=REMOTE, forge="git")
    sync_git, resolve, walk = AsyncMock(), AsyncMock(), AsyncMock()
    with (
        patch("server.code.store.index.CodeRepo", return_value=AsyncMock()),
        patch("server.code.domain.index.repos.configured_repos", return_value=[cfg]),
        patch("server.code.app.index.bootstrap.awaits_first_index", AsyncMock(return_value=False)),
        patch.object(w, "sync_git", sync_git),
        patch.object(w.run_links, "resolve_pending", resolve),
        patch.object(w, "_backfill_windows", walk),
        patch.object(w, "_sync_repo", side_effect=AssertionError("forge sync called")),
        patch.object(w, "_sync_items", side_effect=AssertionError("forge items called")),
        patch.object(w, "_fill_pr_heads", side_effect=AssertionError("forge heads called")),
    ):
        result = await w.run_pass()
        assert result.errors == []
        assert sync_git.await_args.args[0] is cfg and resolve.await_args.args[0] is cfg
        assert walk.await_args.args[0] == []  # the GitHub walk takes no git-history entry
        # A namespace an erasure is purging takes no pass that starts after it.
        sync_git.reset_mock()
        with patch("server.code.app.index.erasing.being_erased", AsyncMock(return_value=True)):
            await w.run_pass()
        assert not sync_git.called


@pytest.mark.asyncio
async def test_the_worker_notes_a_host_with_no_pr_source() -> None:
    from server.code.workers import pr_history as w

    with (
        patch("server.code.store.index.CodeRepo", return_value=AsyncMock()),
        patch(
            "server.code.domain.index.repos.configured_repos",
            return_value=[repo_config(git_remote=GITLAB)],
        ),
    ):
        result = await w.run_pass()
    assert result.note == "PR history is not available for gitlab remotes"
    # The opt-in is named only where it would help.
    assert w.no_source_note(repo_config(git_remote=GITLAB, forge="git")) == result.note
    alias = repo_config(git_remote="git@altssh.gitlab.com:acme/w.git")
    assert w.no_source_note(alias) == result.note
    external = repo_config(git_remote=REMOTE, forge="git", indexer="external")
    assert w.no_source_note(external) == (
        f"{external.label}: PR history not read: the entry is indexed by another Loom instance"
    )


# ---- the backfill command ------------------------------------------------------------


@pytest.mark.asyncio
async def test_backfill_prs_rereads_the_window_or_says_why_it_read_nothing(
    mirror: tuple[Path, dict[str, str]], capsys: pytest.CaptureFixture[str]
) -> None:
    from server.cli import code_prs

    git_dir, shas = mirror
    cfg = _cfg(git_dir)
    ns = cfg.namespace
    # The worker already read to the head; the backfill reads the window again.
    repo = _repo({f"{ns}:git_head": shas["late"], f"{ns}:pr_git_head": shas["late"]})
    args = SimpleNamespace(months=None)
    with (
        patch.object(code_prs, "connect_code_plane", AsyncMock()),
        patch("server.code.store.index.CodeRepo", return_value=repo),
        _worker_at(datetime(2026, 2, 1)),
    ):
        with patch.object(code_prs, "_repo_cfg", return_value=cfg):
            assert await code_prs._backfill_prs(args) == 0
        with patch.object(code_prs, "_repo_cfg", return_value=repo_config(git_remote=GITLAB)):
            assert await code_prs._backfill_prs(args) == 2
        gone = _cfg(git_dir.parent / "gone.git")
        with patch.object(code_prs, "_repo_cfg", return_value=gone):
            assert await code_prs._backfill_prs(args) == 1
    ((_, rows),) = [c.args for c in repo.insert_rows.call_args_list]
    assert sorted(r["pr_number"] for r in rows) == [12, 41, 50]
    assert not repo.set_state.called  # the worker's cursor is the worker's
    out = capsys.readouterr()
    assert "backfill-prs: 3 PRs from the git history" in out.out
    assert "backfill-prs: PR history is not available for gitlab remotes" in out.err
    assert f"backfill-prs: {cfg.label}: PR history not read: no mirror on this host" in out.err
    # A namespace an erasure is purging is not written.
    repo.reset_mock()
    with (
        patch.object(code_prs, "connect_code_plane", AsyncMock()),
        patch("server.code.store.index.CodeRepo", return_value=repo),
        patch.object(code_prs, "_repo_cfg", return_value=cfg),
        patch("server.code.app.index.erasing.being_erased", AsyncMock(return_value=True)),
    ):
        assert await code_prs._backfill_prs(args) == 1
    assert not repo.insert_rows.called
    assert "an erasure is purging the namespace" in capsys.readouterr().err
