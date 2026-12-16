"""`loom code backfill --commit <sha>` pins the indexed tree.

Paired chunking arms are indexed hours apart into sibling namespaces while
the shared bare mirror is fetched by the ingest worker in between; without a
pin each arm would read a different `refs/heads/master`. The pin resolves the
sha in the clone, never fetches, and refuses a rev the clone does not hold.

A full backfill of a namespace indexed at another commit retires the files the
commit it indexes does not have, before it writes that commit as the watermark.
"""

from __future__ import annotations

import argparse
import asyncio
from pathlib import Path
from typing import Any

import pytest

from server.cli import code, code_backfill
from server.code.app.index import gitrepo, ingest
from tests.unit.code_fixtures import repo_config
from tests.unit.test_cli_backfill_second_pass import _backfill, _harness

_SHA = "a1b53e235b973c27aa203c8bba421695b3098856"
# The harness stubs the run's path listing; the retirement tests list a tree.
_BACKFILL_PATHS = code_backfill._backfill_paths


def _args(**kw: object) -> argparse.Namespace:
    base = {"commit": "", "no_fetch": False}
    base.update(kw)
    return argparse.Namespace(**base)


def test_backfill_parser_accepts_commit() -> None:
    parser = argparse.ArgumentParser()
    code.register_code_cli(parser.add_subparsers(dest="cmd"))
    ns = parser.parse_args(["code", "backfill", "--embed", "--no-fetch", "--commit", _SHA[:12]])
    assert ns.commit == _SHA[:12]
    assert ns.no_fetch is True


def test_pinned_commit_is_resolved_and_never_fetched(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def _fetch(*a: object, **k: object) -> None:
        calls.append("fetch")

    async def _head(*a: object) -> str:
        calls.append("head")
        return "f" * 40

    async def _resolve(git_dir: str, rev: str) -> str:
        calls.append(f"resolve:{rev}")
        return _SHA

    monkeypatch.setattr(gitrepo, "fetch", _fetch)
    monkeypatch.setattr(gitrepo, "head_sha", _head)
    monkeypatch.setattr(gitrepo, "resolve_commit", _resolve)
    cfg = repo_config(git_remote="r", git_branch="master")
    got = asyncio.run(code_backfill._backfill_head("/g", cfg, _args(commit=_SHA[:12])))
    assert got == _SHA
    assert calls == [f"resolve:{_SHA[:12]}"]


def test_unpinned_backfill_keeps_fetching_the_tip(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def _fetch(*a: object, **k: object) -> None:
        calls.append("fetch")

    async def _head(*a: object) -> str:
        calls.append("head")
        return "f" * 40

    monkeypatch.setattr(gitrepo, "fetch", _fetch)
    monkeypatch.setattr(gitrepo, "head_sha", _head)
    cfg = repo_config(git_remote="r", git_branch="master")
    assert asyncio.run(code_backfill._backfill_head("/g", cfg, _args())) == "f" * 40
    assert calls == ["fetch", "head"]
    calls.clear()
    assert asyncio.run(code_backfill._backfill_head("/g", cfg, _args(no_fetch=True))) == "f" * 40
    assert calls == ["head"]


def test_resolve_commit_refuses_a_rev_the_clone_lacks(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _git(git_dir: str, *args: str, timeout_s: float = 0.0) -> str:
        raise RuntimeError("fatal: Needed a single revision")

    monkeypatch.setattr(gitrepo, "_git", _git)
    with pytest.raises(ValueError, match="not a commit"):
        asyncio.run(gitrepo.resolve_commit("/g", "deadbeef"))


def test_resolve_commit_returns_the_full_sha(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _git(git_dir: str, *args: str, timeout_s: float = 0.0) -> str:
        assert args == ("rev-parse", "--verify", f"{_SHA[:12]}^{{commit}}")
        return _SHA + "\n"

    monkeypatch.setattr(gitrepo, "_git", _git)
    assert asyncio.run(gitrepo.resolve_commit("/g", _SHA[:12])) == _SHA


_TREE = ["src/a.py", "src/b.py", "docs/guide.md"]  # the commit; the entry indexes src/
_LIVE = ["src/a.py", "src/gone.py", "docs/guide.md", "docs/old.md"]  # the namespace


def _moved(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[Any, dict[str, Any], list]:
    """A backfill of `_TREE` into a namespace that holds `_LIVE`: the store, the
    harness's plan and the files the run retires. A file is retired before the edge
    pass and before the watermark."""
    store, plan = _harness(monkeypatch, tmp_path, [])
    store.live = list(_LIVE)
    cfg = repo_config(
        org="acme", namespace="code-x", git_dir=str(tmp_path), path_prefixes=("src/",)
    )
    retired: list[str] = []

    async def _ls_tree(git_dir: str, sha: str) -> list[str]:
        assert (git_dir, sha) == (str(tmp_path), "f" * 40)
        return list(_TREE)

    async def _tombstone(_repo: Any, org: str, ns: str, *, path: str, embedding_model: str) -> None:
        assert (org, ns) == ("acme", "code-x") and embedding_model
        assert plan["edges"] == 0 and "git_head" not in store.state
        retired.append(path)

    monkeypatch.setattr(code_backfill, "_repo_cfg", lambda _a: cfg)
    monkeypatch.setattr(code_backfill, "_backfill_paths", _BACKFILL_PATHS)
    monkeypatch.setattr(gitrepo, "ls_tree", _ls_tree)
    monkeypatch.setattr(ingest, "tombstone_file", _tombstone)
    return store, plan, retired


def test_a_full_backfill_retires_the_files_its_commit_does_not_have(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store, plan, retired = _moved(monkeypatch, tmp_path)
    assert _backfill(commit=_SHA) == 0
    # docs/guide.md is outside the entry's prefixes and still in the commit: kept
    assert retired == ["docs/old.md", "src/gone.py"]
    assert plan["batches"] == ["src/a.py"] and plan["edges"] == 1
    assert store.state["git_head"] == "f" * 40
    assert f"retired 2 of 2 indexed files that {'f' * 12} does not have" in capsys.readouterr().out


@pytest.mark.parametrize(
    "run",
    [{"paths_file": "repair.txt"}, {"limit": 1}, {"embedding_model_suffix": "-twin"}],
    ids=["repair", "sample", "twin"],
)
def test_a_run_that_does_not_index_the_whole_commit_retires_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, run: dict[str, Any]
) -> None:
    _store, plan, retired = _moved(monkeypatch, tmp_path)
    if "paths_file" in run:
        (tmp_path / "repair.txt").write_text("src/a.py\n")
        run = {"paths_file": str(tmp_path / "repair.txt")}
    assert _backfill(commit=_SHA, **run) == 0
    assert plan["batches"] == ["src/a.py"] and retired == []


@pytest.mark.parametrize("stopped", ["held", "a failed write"])
def test_a_run_that_stops_in_its_index_phase_retires_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, stopped: str
) -> None:
    store, plan, retired = _moved(monkeypatch, tmp_path)
    if stopped == "held":

        async def _held(*_a: object, **_k: object) -> str:
            return "acme's model calls are switched off"

        monkeypatch.setattr(code_backfill, "_held_batch", _held)
    else:
        plan["unwritten"] = {"src/a.py": {"code_files": 1}}
    assert _backfill(commit=_SHA) == 1
    assert retired == [] and "git_head" not in store.state
