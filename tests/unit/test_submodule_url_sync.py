"""A submodule the repository moved to another remote is fetched from the new one: the
compiler tiers' checkouts outlive a .gitmodules change, and `submodule update` alone
keeps fetching from the URL a submodule was first initialized with."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.code.app.index import compiler_tier
from tests.unit.code_fixtures import repo_config
from tests.unit.git_repo import git as _plain_git


def _git(cwd: Path, *args: str) -> str:
    # file:// submodules are refused by default since git 2.38.1
    return _plain_git(cwd, "-c", "protocol.file.allow=always", *args).strip()


def _repo(path: Path, file: str) -> str:
    path.mkdir()
    _git(path, "init", "-q", "-b", "main")
    (path / file).write_text(file)
    _git(path, "add", file)
    _git(path, "commit", "-qm", file)
    return _git(path, "rev-parse", "HEAD")


def _fork(tmp_path: Path) -> tuple[Path, Path, str]:
    """(old remote, its fork, a commit only the fork has)."""
    old, new = tmp_path / "old", tmp_path / "new"
    _repo(old, "a")
    _git(tmp_path, "clone", "-q", str(old), str(new))
    (new / "b").write_text("b")
    _git(new, "add", "b")
    _git(new, "commit", "-qm", "b")
    return old, new, _git(new, "rev-parse", "HEAD")


def _move(repo: Path, sub: str, fork: Path, pin: str) -> None:
    """`repo` moves its submodule `sub` to `fork` and pins `pin`, which only the fork has."""
    _git(repo, "config", "-f", ".gitmodules", f"submodule.{sub}.url", fork.as_uri())
    _git(repo / sub, "fetch", "-q", fork.as_uri(), "main")
    _git(repo / sub, "checkout", "-q", pin)
    _git(repo, "add", ".gitmodules", sub)
    _git(repo, "commit", "-qm", f"move {sub}")


@pytest.fixture
def plain_git(monkeypatch: pytest.MonkeyPatch) -> None:
    """The tier's git jobs run as plain git: the sandbox is not what is tested."""

    async def git(cwd: Path, *args: str, **_: Any) -> None:
        _git(cwd, *args)

    monkeypatch.setattr(compiler_tier, "git", git)


@pytest.mark.asyncio
@pytest.mark.usefixtures("plain_git")
async def test_a_submodule_moved_to_another_remote_is_fetched_from_it(tmp_path: Path) -> None:
    old, new, fork_only = _fork(tmp_path)
    top = tmp_path / "top"
    _repo(top, "readme")
    _git(top, "submodule", "add", "-q", old.as_uri(), "sub")
    _git(top, "commit", "-qm", "sub")
    checkout = tmp_path / "checkout"
    _git(tmp_path, "clone", "-q", str(top), str(checkout))
    _git(checkout, "submodule", "update", "--init", "-q")

    _move(top, "sub", new, fork_only)
    _git(checkout, "pull", "-q", "--no-recurse-submodules")

    await compiler_tier.update_submodules(checkout, repo_config())
    assert _git(checkout / "sub", "rev-parse", "HEAD") == fork_only


@pytest.mark.asyncio
@pytest.mark.usefixtures("plain_git")
async def test_a_nested_submodule_moved_with_its_parent_is_fetched_in_the_same_pass(
    tmp_path: Path,
) -> None:
    old, new, fork_only = _fork(tmp_path)
    # mid has the nested submodule; top pins mid
    mid = tmp_path / "mid"
    _repo(mid, "m")
    _git(mid, "submodule", "add", "-q", old.as_uri(), "leaf")
    _git(mid, "commit", "-qm", "leaf")
    top = tmp_path / "top"
    _repo(top, "readme")
    _git(top, "submodule", "add", "-q", mid.as_uri(), "mid")
    _git(top, "commit", "-qm", "mid")
    checkout = tmp_path / "checkout"
    _git(tmp_path, "clone", "-q", str(top), str(checkout))
    _git(checkout, "submodule", "update", "--init", "--recursive", "-q")

    # mid moves its leaf to the fork, and top pins that mid
    _move(mid, "leaf", new, fork_only)
    _git(top / "mid", "pull", "-q", "--no-recurse-submodules")
    _git(top, "add", "mid")
    _git(top, "commit", "-qm", "bump mid")
    _git(checkout, "pull", "-q", "--no-recurse-submodules")

    await compiler_tier.update_submodules(checkout, repo_config())
    assert _git(checkout / "mid" / "leaf", "rev-parse", "HEAD") == fork_only
