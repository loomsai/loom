"""The commit-coverage memos keep immutable history and drop their least recently read
answer past the cap, so a pair read again answers with no git call while the dropped one
runs its git command once more. The paths memo is also bounded by the paths it holds."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from server.code.app.index import commit_coverage as cc
from server.code.app.index import gitrepo

_HEAD = "f" * 40


def _sha(i: int) -> str:
    return f"{i:040x}"


def _reads_again(read: Callable[[str], Awaitable[Any]], calls: list[str]) -> list[str]:
    """Read pairs 0, 1, 0, 2, 0, 1 with the memo capped at 2: the shas whose git
    command ran."""
    for i in (0, 1, 0, 2, 0, 1):
        asyncio.run(read(_sha(i)))
    return calls


def test_the_ancestry_memo_drops_its_least_recently_read_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def is_ancestor(_g: str, commit: str, _w: str) -> bool:
        calls.append(commit)
        return True

    monkeypatch.setattr(gitrepo, "is_ancestor", is_ancestor)
    monkeypatch.setattr(cc._MEMO, "_maxsize", 2)
    ran = _reads_again(lambda sha: cc.covered("/g", sha, _HEAD), calls)
    # 0 stays (read again before 2 went in); 1 was dropped by 2 and runs again
    assert ran == [_sha(0), _sha(1), _sha(2), _sha(1)]


def test_the_count_memo_drops_its_least_recently_read_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def commit_count_between(_g: str, commit: str, _w: str) -> int:
        calls.append(commit)
        return 5

    monkeypatch.setattr(gitrepo, "commit_count_between", commit_count_between)
    monkeypatch.setattr(cc._COUNT_MEMO, "_maxsize", 2)
    ran = _reads_again(lambda sha: cc._commits_since("/g", sha, _HEAD), calls)
    assert ran == [_sha(0), _sha(1), _sha(2), _sha(1)]


def test_the_paths_memo_drops_its_least_recently_read_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    async def diff_name_only(_g: str, commit: str, _h: str, **_k: Any) -> list[str]:
        calls.append(commit)
        return ["src/a.cpp"]

    monkeypatch.setattr(gitrepo, "diff_name_only", diff_name_only)
    monkeypatch.setattr(cc._PATHS_MEMO, "_maxsize", 2)
    ran = _reads_again(lambda sha: cc._paths_since("/g", sha, _HEAD), calls)
    assert ran == [_sha(0), _sha(1), _sha(2), _sha(1)]


def test_a_failed_read_is_not_memoized(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[str] = []

    async def diff_name_only(*_a: Any, **_k: Any) -> list[str]:
        calls.append("diff")
        raise gitrepo.GitError("unknown revision")

    monkeypatch.setattr(gitrepo, "diff_name_only", diff_name_only)
    assert asyncio.run(cc._paths_since("/g", "a" * 40, _HEAD)) is None
    assert asyncio.run(cc._paths_since("/g", "a" * 40, _HEAD)) is None
    assert calls == ["diff", "diff"] and len(cc._PATHS_MEMO) == 0


def test_the_paths_memo_is_bounded_by_the_paths_it_holds(monkeypatch: pytest.MonkeyPatch) -> None:
    """Four 100,000-path ranges fill the 400,000-path bound: a fifth drops the least
    recently read one and counts it, and one range larger than the bound is still held."""
    big = [f"src/{i}.cpp" for i in range(100_000)]

    async def diff_name_only(*_a: Any, **_k: Any) -> list[str]:
        return big

    monkeypatch.setattr(gitrepo, "diff_name_only", diff_name_only)
    evicted = cc._PATHS_MEMO.evicted
    for i in range(5):
        asyncio.run(cc._paths_since("/g", _sha(i), _HEAD))
    assert len(cc._PATHS_MEMO) == 4 and cc._PATHS_MEMO.weight == 400_000
    assert ("/g", _sha(0), _HEAD) not in cc._PATHS_MEMO
    assert cc._PATHS_MEMO.evicted == evicted + 1
    monkeypatch.setattr(cc._PATHS_MEMO, "maxweight", 50_000)
    asyncio.run(cc._paths_since("/g", _sha(9), _HEAD))
    assert len(cc._PATHS_MEMO) == 1 and ("/g", _sha(9), _HEAD) in cc._PATHS_MEMO
