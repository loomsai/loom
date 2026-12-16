"""`gitrepo.last_commits`: per path, the newest first-parent commit of a range that changed
it, with its author and its rank in the range; and `last_commit` for one path at a
commit. A document mark names the commit that changed its code, and a mirrored
document's close names the commit that last changed its file.

A defect these fail on: a path matched to an older commit than the newest, a renamed
file found by one of its paths only, a deleted path with no commit, a merge's
second-parent commits counted as the range's (their ranks and authors are not the
trunk's), and a path git quotes in its line output read back as another name."""

from __future__ import annotations

import asyncio
import os
import subprocess
from pathlib import Path

import pytest

from server.code.app.index import gitrepo


def _git(cwd: Path, *args: str, author: str = "ada") -> str:
    env = os.environ | {
        "GIT_AUTHOR_NAME": author,
        "GIT_AUTHOR_EMAIL": f"{author}@example.invalid",
        "GIT_COMMITTER_NAME": "ci",
        "GIT_COMMITTER_EMAIL": "ci@example.invalid",
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": "/dev/null",
    }
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True, env=env
    ).stdout.strip()


def _commit(wt: Path, files: dict[str, str | None], *, author: str = "ada") -> str:
    for path, text in files.items():
        if text is None:
            _git(wt, "rm", "-q", path)
            continue
        (wt / path).parent.mkdir(parents=True, exist_ok=True)
        (wt / path).write_text(text)
        _git(wt, "add", path)
    _git(wt, "commit", "-q", "-m", "change", author=author)
    return _git(wt, "rev-parse", "HEAD")


@pytest.fixture
def wt(tmp_path: Path) -> Path:
    root = tmp_path / "w"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    return root


def test_each_path_takes_its_newest_commit_with_author_and_rank(wt: Path) -> None:
    base = _commit(wt, {"a.py": "1\n", "b.py": "1\n", "c.py": "1\n"})
    first = _commit(wt, {"a.py": "2\n", "b.py": "2\n"}, author="bob")
    second = _commit(wt, {"a.py": "3\n"}, author="cyd")
    found = asyncio.run(
        gitrepo.last_commits(str(wt / ".git"), base, second, ["a.py", "b.py", "c.py"])
    )
    assert (found["a.py"].sha, found["a.py"].author, found["a.py"].rank) == (second, "cyd", 0)
    assert (found["b.py"].sha, found["b.py"].author, found["b.py"].rank) == (first, "bob", 1)
    assert "c.py" not in found  # unchanged in the range


def test_a_rename_is_found_by_its_old_and_new_path_and_a_deletion_by_its_path(wt: Path) -> None:
    base = _commit(wt, {"old.py": "x = 1\n", "gone.py": "y = 1\n"})
    _git(wt, "mv", "old.py", "new.py")
    moved = _commit(wt, {})
    deleted = _commit(wt, {"gone.py": None}, author="bob")
    found = asyncio.run(
        gitrepo.last_commits(str(wt / ".git"), base, deleted, ["old.py", "new.py", "gone.py"])
    )
    assert found["old.py"].sha == found["new.py"].sha == moved
    assert (found["gone.py"].sha, found["gone.py"].author) == (deleted, "bob")


def test_a_merge_counts_on_its_first_parent(wt: Path) -> None:
    base = _commit(wt, {"a.py": "1\n"})
    _git(wt, "checkout", "-q", "-b", "topic")
    _commit(wt, {"a.py": "2\n"}, author="bob")
    _git(wt, "checkout", "-q", "main")
    _commit(wt, {"other.py": "1\n"})
    _git(wt, "merge", "-q", "--no-ff", "-m", "merge topic", "topic", author="cyd")
    merge = _git(wt, "rev-parse", "HEAD")
    found = asyncio.run(gitrepo.last_commits(str(wt / ".git"), base, merge, ["a.py"]))
    assert (found["a.py"].sha, found["a.py"].author, found["a.py"].rank) == (merge, "cyd", 0)


def test_a_path_git_would_quote_finds_its_commit(wt: Path) -> None:
    """A quote, a backslash or a tab in a name is C-quoted in git's line output; the
    names are read NUL-separated, as written."""
    odd = ['say "hi".py', "back\\slash.py", "tab\there.py"]
    base = _commit(wt, dict.fromkeys(odd, "1\n"))
    changed = _commit(wt, dict.fromkeys(odd, "2\n"), author="bob")
    found = asyncio.run(gitrepo.last_commits(str(wt / ".git"), base, changed, odd))
    assert {path: (ref.sha, ref.author) for path, ref in found.items()} == dict.fromkeys(
        odd, (changed, "bob")
    )


def test_last_commit_names_the_newest_commit_at_a_commit(wt: Path) -> None:
    first = _commit(wt, {"a.py": "1\n"})
    _commit(wt, {"b.py": "1\n"}, author="bob")
    head = _git(wt, "rev-parse", "HEAD")
    ref = asyncio.run(gitrepo.last_commit(str(wt / ".git"), head, "a.py"))
    assert ref is not None and (ref.sha, ref.author) == (first, "ada")
    assert asyncio.run(gitrepo.last_commit(str(wt / ".git"), head, "none.py")) is None
