"""`gitrepo.first_commits`: per path, the newest first-parent commit reachable from a head
that added it, the start of the path's current life. A repository document's creation
date is that commit's time.

A defect these fail on: an edited file dated from its last edit, a moved file dated from
its first add under the old path, a deleted and re-added file dated from its first life,
a file added on a branch dated from the branch's commit rather than the merge that
brought it to the trunk, more paths than one git call takes losing some, and a path that
starts with `-` or holds glob characters read as an option or a pattern."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from server.code.app.index import gitrepo


def _git(cwd: Path, *args: str, at: int = 0) -> str:
    when = f"{1_709_294_400 + 86_400 * at} +0000"
    env = os.environ | {
        "GIT_AUTHOR_NAME": "ada",
        "GIT_AUTHOR_EMAIL": "ada@example.invalid",
        "GIT_COMMITTER_NAME": "ci",
        "GIT_COMMITTER_EMAIL": "ci@example.invalid",
        "GIT_AUTHOR_DATE": when,
        "GIT_COMMITTER_DATE": when,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
    }
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


class _Repo:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.day = 0
        _git(root, "init", "-q", "-b", "main")

    def commit(self, files: dict[str, str | None]) -> str:
        for path, text in files.items():
            if text is None:
                _git(self.root, "rm", "-q", "--", path)
                continue
            (self.root / path).parent.mkdir(parents=True, exist_ok=True)
            (self.root / path).write_text(text)
            _git(self.root, "add", "--", path)
        _git(self.root, "commit", "-q", "--allow-empty", "-m", "change", at=self.day)
        self.day += 1
        return _git(self.root, "rev-parse", "HEAD")

    def git(self, *args: str) -> str:
        out = _git(self.root, *args, at=self.day)
        self.day += 1
        return out

    def first(self, head: str, paths: list[str]) -> dict[str, gitrepo.CommitRef]:
        return asyncio.run(gitrepo.first_commits(str(self.root / ".git"), head, paths))


@pytest.fixture
def repo(tmp_path: Path) -> _Repo:
    root = tmp_path / "w"
    root.mkdir()
    return _Repo(root)


def test_an_edited_and_then_moved_file_dates_from_the_move(repo: _Repo) -> None:
    added = repo.commit({"a.md": "1\n", "b.md": "1\n"})
    repo.commit({"a.md": "2\n", "b.md": "2\n"})
    repo.git("mv", "a.md", "c.md")
    moved = repo.commit({})
    found = repo.first(moved, ["b.md", "c.md"])
    assert found["b.md"].sha == added  # an edit is no add
    assert found["c.md"].sha == moved  # a move adds the new path
    assert found["c.md"].time == int(repo.git("show", "-s", "--format=%ct", moved))


def test_a_deleted_and_re_added_file_dates_from_the_re_add(repo: _Repo) -> None:
    repo.commit({"a.md": "1\n"})
    repo.commit({"a.md": None})
    again = repo.commit({"a.md": "back\n"})
    head = repo.commit({"a.md": "edited\n"})
    assert repo.first(head, ["a.md"])["a.md"].sha == again


def test_a_file_added_on_a_branch_dates_from_the_merge_on_the_trunk(repo: _Repo) -> None:
    repo.commit({"README.md": "1\n"})
    repo.git("checkout", "-q", "-b", "topic")
    on_branch = repo.commit({"docs/new.md": "new\n"})
    repo.git("checkout", "-q", "main")
    repo.commit({"README.md": "2\n"})
    repo.git("merge", "-q", "--no-ff", "-m", "merge topic", "topic")
    merge = repo.git("rev-parse", "HEAD")
    found = repo.first(merge, ["docs/new.md", "README.md"])
    assert found["docs/new.md"].sha == merge != on_branch


def test_more_paths_than_one_call_takes_are_all_dated(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(gitrepo, "_LOG_PATHS", 3)
    head = repo.commit({f"d/{i}.md": f"{i}\n" for i in range(8)})
    found = repo.first(head, [f"d/{i}.md" for i in range(8)])
    assert sorted(found) == sorted(f"d/{i}.md" for i in range(8))
    assert {ref.sha for ref in found.values()} == {head}


def test_a_path_like_an_option_or_a_glob_stays_literal(repo: _Repo) -> None:
    head = repo.commit({"-v.md": "dash\n", "*.md": "star\n", "a.md": "a\n"})
    later = repo.commit({"b.md": "b\n"})
    found = repo.first(later, ["-v.md", "*.md"])
    assert set(found) == {"-v.md", "*.md"} and {r.sha for r in found.values()} == {head}


def test_no_paths_run_no_git(repo: _Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    head = repo.commit({"a.md": "1\n"})

    async def no_git(*args: object, **kw: object) -> str:
        raise AssertionError("git ran")

    monkeypatch.setattr(gitrepo, "_git", no_git)
    assert repo.first(head, []) == {}
