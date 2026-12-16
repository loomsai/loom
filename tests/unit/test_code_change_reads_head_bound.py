"""A read that names a change stays inside the namespace's indexed head. The ledger and the
mirror run ahead of an index of an older checkout, so a PR number, a merge commit or a
window can name a change the index does not have: it reads as one nobody recorded, and a
namespace at its branch tip reads what it read before. The ledger reads run real SQL on
clickhouse-local; the mirror predicate runs real git on a repository the test builds."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app.index import commit_coverage, history_bound
from server.code.store.index import CodeRepo
from tests.unit import clickhouse_local
from tests.unit.test_code_history_head_bound import (
    _SHA,
    _START,
    NS,
    ORG,
    _git,
    _head_at,
    _merged_at,
    _numbers,
    _Read,
    local,
)
from tests.unit.test_code_history_head_bound import chain as chain  # the fixture

_YEAR_AGO = _START - timedelta(days=365)
_PATHS = ["src/x.py"]


def _pr(number: int, title: str = "Fix quota") -> str:
    return (
        "INSERT INTO loom.code_pr_history (org, namespace, pr_number, title, author, labels, "
        "files, merge_commit_sha, merged_at, lexemes, linked_issues) VALUES "
        f"('{ORG}', '{NS}', {number}, '{title}', 'dev', ['pr-bugfix'], {_PATHS!r}, "
        f"'{_SHA[number]}', '{_merged_at(number):%Y-%m-%d %H:%M:%S}', 'quota fix', [7])"
    )


def _comment(pr: int) -> str:
    return (
        "INSERT INTO loom.code_pr_reviews (org, namespace, pr_number, comment_id, path, line, "
        f"author, body, comment_created_at) VALUES ('{ORG}', '{NS}', {pr}, {pr}, 'src/x.py', 3, "
        f"'reviewer', 'this branch needs the lock held across the whole read, see below', "
        f"'{_START - timedelta(days=90):%Y-%m-%d %H:%M:%S}')"
    )


def _pack(pr: int) -> str:
    return (
        "INSERT INTO loom.code_context_packs (org, namespace, pr_number, merge_commit_sha, pack) "
        f"VALUES ('{ORG}', '{NS}', {pr}, '{str(pr % 10) * 40}', 'pack of {pr}')"
    )


def _brief(pr: int) -> str:
    return (
        "INSERT INTO loom.code_review_briefs (org, namespace, pr_number, merge_sha, payload) "
        f"VALUES ('{ORG}', '{NS}', {pr}, '{str(pr % 10) * 40}', '{{}}')"
    )


def _repo(*state: str) -> CodeRepo:
    """The ledger holds changes 1 to 4. The rows about a change (a review comment, a
    context pack, a review brief) are of changes 2 and 3, and of 9, which the ledger
    does not hold. The comment on change 3 was written before change 2 merged: a PR is
    reviewed while it is open."""
    tables = ("code_pr_history", "code_index_state", "code_pr_reviews", "code_context_packs")
    return CodeRepo(
        clickhouse_local.LocalCH(
            *(clickhouse_local.ddl(t) for t in (*tables, "code_review_briefs")),
            *(_pr(n) for n in (1, 2, 3, 4)),
            *(row(n) for row in (_comment, _pack, _brief) for n in (2, 3, 9)),
            *state,
        )
    )


def _held(rows: dict[int, Any]) -> list[int]:
    return sorted(rows)


async def _merge_commits(r: CodeRepo) -> Any:
    return await r.merge_commits_of(ORG, NS, [1, 2, 3, 4])


async def _merge_commit(r: CodeRepo) -> Any:
    return [await r.merge_commit_of(ORG, NS, n) for n in (2, 3)]


async def _by_number(r: CodeRepo) -> Any:
    return _held(await r.prs_by_number(ORG, NS, [1, 2, 3, 4]))


async def _records(r: CodeRepo) -> Any:
    return _held(await r.pr_records_by_number(ORG, NS, [1, 2, 3, 4]))


async def _facts(r: CodeRepo) -> Any:
    return [bool(await r.pr_facts(ORG, NS, n)) for n in (2, 3)]


async def _merge_facts(r: CodeRepo) -> Any:
    by_number = [await r.pr_merge_facts(ORG, NS, pr_number=n) for n in (2, 3)]
    by_commit = [await r.pr_merge_facts(ORG, NS, merge_sha=_SHA[n]) for n in (2, 3)]
    return [row and int(row["pr_number"]) for row in (*by_number, *by_commit)]


async def _in_window(r: CodeRepo) -> Any:
    rows = await r.pr_history_in_window(ORG, NS, "src/x.py", since=_YEAR_AGO, until=_START)
    return _numbers(rows)


async def _touching(r: CodeRepo) -> Any:
    rows = await r.prs_touching_in_window(
        ORG, NS, paths=_PATHS, dirs=[], before=_START, after=_YEAR_AGO, limit=10
    )
    return _numbers(rows)


async def _labelled(r: CodeRepo) -> Any:
    rows = await r.labelled_fixes_in_window(ORG, NS, since=_YEAR_AGO, label_prefix="pr-bugfix")
    return _numbers(rows)


async def _comments(r: CodeRepo) -> Any:
    return _numbers(await r.review_comments_for(ORG, NS, _PATHS))


async def _context_pack(r: CodeRepo) -> Any:
    return [bool(await r.context_pack(ORG, NS, n)) for n in (2, 3, 9)]


async def _context_packs(r: CodeRepo) -> Any:
    rows, total = await r.list_context_packs(ORG, NS, limit=10, offset=0)
    one, _ = await r.list_context_packs(ORG, NS, limit=10, offset=0, pr_number=3)
    return _numbers(rows), total, _numbers(one)


async def _review_brief(r: CodeRepo) -> Any:
    by_number = [await r.review_brief(ORG, NS, pr_number=n) for n in (2, 3, 9)]
    by_commit = [await r.review_brief(ORG, NS, merge_sha=str(n) * 40) for n in (2, 3, 9)]
    return [bool(row) for row in (*by_number, *by_commit)]


# Each reader with what it returns inside the head at change 2, and at the branch tip.
_READS: list[tuple[str, _Read, Any, Any]] = [
    ("merge_commits_of", _merge_commits, {n: _SHA[n] for n in (1, 2)}, dict(_SHA)),
    ("merge_commit_of", _merge_commit, [_SHA[2], ""], [_SHA[2], _SHA[3]]),
    ("prs_by_number", _by_number, [1, 2], [1, 2, 3, 4]),
    ("pr_records_by_number", _records, [1, 2], [1, 2, 3, 4]),
    ("pr_facts", _facts, [True, False], [True, True]),
    ("pr_merge_facts", _merge_facts, [2, None, 2, None], [2, 3, 2, 3]),
    ("pr_history_in_window", _in_window, [1, 2], [1, 2, 3, 4]),
    ("prs_touching_in_window", _touching, [1, 2], [1, 2, 3, 4]),
    ("labelled_fixes_in_window", _labelled, [1, 2], [1, 2, 3, 4]),
    ("review_comments_for", _comments, [2, 9], [2, 3, 9]),
    ("context_pack", _context_pack, [True, False, True], [True, True, True]),
    ("list_context_packs", _context_packs, ([2, 9], 2, []), ([2, 3, 9], 3, [3])),
    ("review_brief", _review_brief, [True, False, True] * 2, [True] * 6),
]
_IDS = [name for name, *_ in _READS]


@local
@pytest.mark.parametrize(("read", "inside"), [(r, i) for _, r, i, _ in _READS], ids=_IDS)
@pytest.mark.asyncio
async def test_a_change_the_indexed_head_does_not_contain_is_not_read(
    read: _Read, inside: Any
) -> None:
    """The index is at change 2 and the ledger runs through change 4. Changes 3 and 4
    are not read by number, by merge commit or inside a window that spans them, and no
    row about them is: a review comment on change 3 written before the head, its
    context pack, its review brief. A row about a change the ledger does not hold
    stays."""
    assert await read(_repo(*_head_at(2))) == inside


@local
@pytest.mark.parametrize(("read", "whole"), [(r, w) for _, r, _, w in _READS], ids=_IDS)
@pytest.mark.asyncio
async def test_a_namespace_at_its_branch_tip_reads_every_change(read: _Read, whole: Any) -> None:
    assert await read(_repo(*_head_at(4))) == whole


@local
@pytest.mark.asyncio
async def test_a_later_change_reads_as_a_number_the_ledger_does_not_hold() -> None:
    """The answer for a change outside the head is the answer for a number, or a merge
    commit, nobody recorded: the same empty shape, with nothing that says it exists."""
    repo = _repo(*_head_at(2))
    assert await repo.prs_by_number(ORG, NS, [3]) == await repo.prs_by_number(ORG, NS, [77])
    assert await repo.pr_records_by_number(ORG, NS, [3]) == {}
    assert await repo.merge_commits_of(ORG, NS, [3, 4]) == {}
    assert await repo.merge_commit_of(ORG, NS, 3) == await repo.merge_commit_of(ORG, NS, 77)
    assert await repo.pr_facts(ORG, NS, 3) is None and await repo.pr_facts(ORG, NS, 77) is None
    for unknown in ({"pr_number": 77}, {"merge_sha": "f" * 40}):
        assert await repo.pr_merge_facts(ORG, NS, **unknown) is None
    assert await repo.pr_merge_facts(ORG, NS, pr_number=3) is None
    assert await repo.pr_merge_facts(ORG, NS, merge_sha=_SHA[3]) is None
    assert await repo.context_pack(ORG, NS, 3) is None
    assert await repo.review_brief(ORG, NS, pr_number=3, merge_sha="3" * 40) is None


@local
@pytest.mark.asyncio
async def test_the_bound_needs_a_row_for_the_current_head_and_the_whole_ledger_is_a_choice() -> (
    None
):
    """No published row, or a row resolved for another head, bounds nothing, as for the
    reads that rank by history. The ingest reads the change it is indexing before the
    head moves to it (`within_head=False`), and code.pr_check's pool is the whole
    ledger."""
    for unbound in (_repo(), _repo(*_head_at(2, resolved_for=1))):
        assert await _by_number(unbound) == [1, 2, 3, 4]
        assert await _comments(unbound) == [2, 3, 9]
        assert await _review_brief(unbound) == [True] * 6
    repo = _repo(*_head_at(2))
    ahead = await repo.pr_merge_facts(ORG, NS, pr_number=3, within_head=False)
    assert ahead is not None and int(ahead["pr_number"]) == 3
    assert _numbers(await repo.merged_prs_full(ORG, NS, [1, 2, 3, 4])) == [1, 2, 3, 4]


@local
@pytest.mark.asyncio
async def test_a_backport_merged_after_the_indexed_head_is_not_this_branchs_record() -> None:
    """`Backport #7 …` landed twice on the branch: once inside the head, once after."""
    titled = [
        _pr(2, "Backport #7 to 26.3: Fix quota").replace(", 2, ", ", 12, "),
        _pr(3, "Backport #7 to 26.3: Fix quota again").replace(", 3, ", ", 13, "),
    ]
    old, tip = _repo(*titled, *_head_at(2)), _repo(*titled, *_head_at(4))
    assert _numbers(await old.backport_prs_titled(ORG, NS, 7)) == [12]
    assert _numbers(await tip.backport_prs_titled(ORG, NS, 7)) == [12, 13]


# ---------------------------------------------------------------- the items sync


def _item(number: int, *, is_pr: bool, state: str, merged_days_ago: int | None = None) -> str:
    merged = (
        f"'{_START - timedelta(days=merged_days_ago):%Y-%m-%d %H:%M:%S}'"
        if merged_days_ago is not None
        else "NULL"
    )
    return (
        "INSERT INTO loom.code_gh_items (org, namespace, number, is_pr, state, author, title, "
        f"opened_at, closed_at, merged_at, updated_at) VALUES ('{ORG}', '{NS}', {number}, "
        f"{int(is_pr)}, '{state}', 'dev', 'title of {number}', "
        f"'{_START - timedelta(days=100):%Y-%m-%d %H:%M:%S}', {merged}, {merged}, "
        f"'{_START - timedelta(days=1):%Y-%m-%d %H:%M:%S}')"
    )


def _items_repo(*state: str) -> CodeRepo:
    """The ledger holds changes 1 to 4, merged 60, 30, 10 and 5 days ago. The items sync
    holds the PRs 2 and 3, PR 8 merged two days ago that the ledger has not caught up
    with, an open PR, a PR closed without a merge, and an issue."""
    return CodeRepo(
        clickhouse_local.LocalCH(
            *(clickhouse_local.ddl(t) for t in ("code_pr_history", "code_index_state")),
            clickhouse_local.ddl("code_gh_items"),
            *(_pr(n) for n in (1, 2, 3, 4)),
            _item(2, is_pr=True, state="closed", merged_days_ago=30),
            _item(3, is_pr=True, state="closed", merged_days_ago=10),
            _item(8, is_pr=True, state="closed", merged_days_ago=2),
            _item(5, is_pr=True, state="open"),
            _item(6, is_pr=True, state="closed"),
            _item(7, is_pr=False, state="closed"),
            *state,
        )
    )


_ITEMS = [2, 3, 5, 6, 7, 8]


@local
@pytest.mark.asyncio
async def test_a_pr_merged_after_the_indexed_head_is_a_number_the_items_sync_lacks() -> None:
    """The items sync follows the forge to now. With the index at change 2, the PRs
    merged after it answer as a number nobody recorded; an issue, an open PR, a PR
    closed without a merge and a PR merged inside the head are read as at the tip."""
    old = _items_repo(*_head_at(2))
    assert sorted(await old.items_by_number(ORG, NS, _ITEMS)) == [2, 5, 6, 7]
    assert await old.items_by_number(ORG, NS, [3]) == await old.items_by_number(ORG, NS, [77])
    assert sorted(await _items_repo(*_head_at(4)).items_by_number(ORG, NS, [2, 3, 5, 6, 7])) == [
        2,
        3,
        5,
        6,
        7,
    ]
    for unbound in (_items_repo(), _items_repo(*_head_at(2, resolved_for=1))):
        assert sorted(await unbound.items_by_number(ORG, NS, _ITEMS)) == _ITEMS


@local
@pytest.mark.asyncio
async def test_a_pr_merged_after_the_indexed_head_has_no_head_row() -> None:
    """The row a brief of a posted post-image takes its title and author from. With the
    index at change 2, a PR merged after it answers as a number nobody recorded; an
    open PR, one closed without a merge and one merged inside the head are read, and an
    issue is no PR at any head."""
    old = _items_repo(*_head_at(2))
    assert [bool(await old.gh_pr_head(ORG, NS, n)) for n in _ITEMS] == [
        True,  # 2: merged inside the head
        False,  # 3: merged after it
        True,  # 5: open
        True,  # 6: closed without a merge
        False,  # 7: an issue
        False,  # 8: merged after it, and the ledger has not caught up
    ]
    assert await old.gh_pr_head(ORG, NS, 3) is None and await old.gh_pr_head(ORG, NS, 77) is None
    for unbound in (_items_repo(), _items_repo(*_head_at(2, resolved_for=1))):
        assert [bool(await unbound.gh_pr_head(ORG, NS, n)) for n in (2, 3, 8)] == [True] * 3


@local
@pytest.mark.asyncio
async def test_a_read_that_dates_a_number_takes_the_whole_items_sync() -> None:
    """When a number was opened is the forge's fact, whatever commit the index is at:
    `within_head=False` reads a PR merged after the indexed head too."""
    old = _items_repo(*_head_at(2))
    assert sorted(await old.items_by_number(ORG, NS, _ITEMS, within_head=False)) == _ITEMS


class _Memory:
    def __init__(self, key: str, content: str) -> None:
        self.memory_key, self.content_excerpt = key, content


class _DatedCH(clickhouse_local.LocalCH):
    """clickhouse-local answers in JSON; the driver hands a reader `opened_at` as a
    datetime, which the gate compares with its anchor."""

    async def query_all(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> Any:
        rows = await super().query_all(sql, params, **kw)
        for row in rows:
            if isinstance(row.get("opened_at"), str):
                row["opened_at"] = datetime.fromisoformat(row["opened_at"])
        return rows


@local
@pytest.mark.asyncio
async def test_the_as_of_gate_dates_a_pr_merged_after_the_indexed_head(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The memory gate drops a memory citing a number opened after the `as_of` anchor.
    Both PRs were opened 100 days ago; 1002 merged inside the indexed head and 1003
    after it. With the anchor before they were opened, the memories citing them are
    dropped at this head as at the branch tip, and kept once the anchor is past their
    open date."""
    from server.code.app import reads
    from server.memory.app import code_grounding

    repo = CodeRepo(
        _DatedCH(
            *(clickhouse_local.ddl(t) for t in ("code_pr_history", "code_index_state")),
            clickhouse_local.ddl("code_gh_items"),
            *(_pr(n) for n in (1, 2, 3, 4)),
            _item(1002, is_pr=True, state="closed", merged_days_ago=40),
            _item(1003, is_pr=True, state="closed", merged_days_ago=10),
            *_head_at(2),
        )
    )
    monkeypatch.setattr(reads, "code_index", lambda: repo)
    memories = [
        _Memory("inside", "PR #1002 moved the quota check"),
        _Memory("after", "PR #1003 fixed the quota"),
        _Memory("plain", "the quota is per user"),
    ]

    async def kept(days_ago: int) -> list[str]:
        asked = SimpleNamespace(as_of=(_START - timedelta(days=days_ago)).replace(tzinfo=None))
        out = await code_grounding._gate_future_prs(memories, asked, None, code_target=(ORG, NS))
        return [m.memory_key for m in out]

    assert await kept(200) == ["plain"]
    assert await kept(50) == ["inside", "after", "plain"]


@local
@pytest.mark.asyncio
async def test_merged_past_head_asks_the_ledger_and_the_items_sync() -> None:
    old = _items_repo(*_head_at(2))
    # 3: both hold it; 4: the ledger alone; 8: the items sync alone
    assert [await old.merged_past_head(ORG, NS, n) for n in (3, 4, 8)] == [True] * 3
    # merged inside the head, open, closed without a merge, an issue, unknown, no number
    assert [await old.merged_past_head(ORG, NS, n) for n in (1, 2, 5, 6, 7, 77, 0)] == [False] * 7
    tip = _items_repo(*_head_at(4))
    assert [await tip.merged_past_head(ORG, NS, n) for n in (3, 4)] == [False, False]
    assert not await _items_repo().merged_past_head(ORG, NS, 3), "no bound row bounds nothing"


# ---------------------------------------------------------------- a commit on the mirror


@pytest.mark.asyncio
async def test_the_indexed_head_contains_itself_and_its_ancestors_only(
    chain: tuple[str, list[str]],
) -> None:
    """The mirror holds three commits and the index is at the second. A read that names
    the third, by its full sha or an abbreviation, is told what a read naming a commit
    the mirror lacks is told."""
    git_dir, (first, head, later) = chain
    commit_coverage.reset()
    assert await history_bound.contains(git_dir, head, head)
    assert await history_bound.contains(git_dir, head, first)
    assert await history_bound.contains(git_dir, head, first[:10])
    assert not await history_bound.contains(git_dir, head, later)
    assert not await history_bound.contains(git_dir, head, later[:10])
    assert not await history_bound.contains(git_dir, head, "f" * 40)
    assert not await history_bound.contains(git_dir, head, "not a revision")
    # at the branch tip every commit of the branch is inside
    assert all([await history_bound.contains(git_dir, later, sha) for sha in (first, head, later)])


@pytest.mark.asyncio
async def test_no_head_bounds_nothing_and_no_mirror_places_nothing(
    chain: tuple[str, list[str]],
) -> None:
    """A namespace with nothing indexed has no head to stay inside. A host without the
    mirror, or a head the mirror lacks, cannot place a commit: it is not contained."""
    git_dir, (first, head, later) = chain
    commit_coverage.reset()
    assert await history_bound.contains(git_dir, "", later)
    assert await history_bound.contains("", head, head), "the head is itself, mirror or not"
    assert not await history_bound.contains("", head, first)
    assert not await history_bound.contains(git_dir, "e" * 40, first)


class _State:
    def __init__(self, head: str) -> None:
        self.head = head
        self.reads: list[tuple[str, str, str]] = []

    async def get_state(self, org: str, ns: str, key: str) -> str:
        self.reads.append((org, ns, key))
        return self.head


@pytest.mark.asyncio
async def test_holds_asks_the_namespaces_own_head(chain: tuple[str, list[str]]) -> None:
    git_dir, (first, head, later) = chain
    commit_coverage.reset()
    repo = _State(head)
    assert await history_bound.holds(repo, ORG, NS, git_dir, first)
    assert not await history_bound.holds(repo, ORG, NS, git_dir, later)
    assert repo.reads == [(ORG, NS, "git_head")] * 2
    assert await history_bound.holds(_State(""), ORG, NS, git_dir, later)


# ---------------------------------------------------------------- a pull request's head


class _Placed(_State):
    """The indexed head, and the PRs the ledger or the items sync records as merged
    after it."""

    def __init__(self, head: str, merged_later: tuple[int, ...] = ()) -> None:
        super().__init__(head)
        self.merged_later = merged_later

    async def merged_past_head(self, org: str, ns: str, pr_number: int) -> bool:
        return pr_number in self.merged_later


def _pull_heads(git_dir: str, heads: dict[int, str]) -> None:
    for number, sha in heads.items():
        subprocess.run(
            ["git", "--git-dir", git_dir, "update-ref", f"refs/pull/{number}/head", sha],
            check=True,
        )


def _off_branch(git_dir: str, parent: str) -> str:
    """A commit on `parent` that no branch holds: the head of a PR's own branch."""
    work = Path(git_dir).parent
    tree = subprocess.run(
        ["git", "--git-dir", git_dir, "rev-parse", f"{parent}^{{tree}}"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return _git(work, "commit-tree", tree, "-p", parent, "-m", f"a branch off {parent[:7]}")


@pytest.mark.asyncio
async def test_a_pull_head_is_read_for_an_unmerged_change_only(
    chain: tuple[str, list[str]],
) -> None:
    """The mirror keeps `refs/pull/N/head` after the merge. With the index at the second
    of three commits, the head of a PR merged later answers as one the mirror lacks:
    on the branch past the head (1), or off the branch and recorded as merged after it
    (2: a squash). An open PR's head (3), one merged inside the head (4) and a head
    based past it that no record calls merged (5) are read."""
    git_dir, (first, head, later) = chain
    commit_coverage.reset()
    squashed, opened, ahead = (_off_branch(git_dir, p) for p in (first, head, later))
    assert len({squashed, opened, ahead}) == 3
    _pull_heads(git_dir, {1: later, 2: squashed, 3: opened, 4: first, 5: ahead})
    repo = _Placed(head, merged_later=(1, 2))

    async def read(pr: int, r: Any = repo) -> str:
        return await history_bound.pull_head(r, ORG, NS, git_dir, "main", pr)

    assert await read(1) == "" and await read(2) == ""
    assert await read(1) == await read(77), "as a number the mirror has no head for"
    assert [await read(n) for n in (3, 4, 5)] == [opened, first, ahead]
    # the mirror alone places a head on the branch; a squash needs the record
    assert await read(1, _Placed(head)) == "" and await read(2, _Placed(head)) == squashed
    # at the branch tip, and with nothing indexed, every head is read
    for unbounded in (_Placed(later), _Placed("")):
        assert await read(1, unbounded) == later
    # a branch the mirror does not have places nothing: the head is not read
    assert await history_bound.pull_head(repo, ORG, NS, git_dir, "no-such-branch", 3) == ""


@pytest.mark.asyncio
async def test_a_head_sha_is_read_for_an_unmerged_change_only(
    chain: tuple[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """`code.conventions` reads a `head_sha` as it reads a pull head. With the index at
    the second of three commits, a commit on the branch past the head, and the head of
    a PR recorded as merged after it (a squash), answer as a commit the mirror lacks. An
    open change's head and a commit the indexed head contains are read."""
    from server.code.app import conventions

    git_dir, (first, head, later) = chain
    commit_coverage.reset()
    squashed, opened = (_off_branch(git_dir, p) for p in (first, head))

    class _Ledger(_Placed):
        async def pr_facts(self, org: str, ns: str, pr_number: int) -> None:
            return None  # the ledger read is bounded too: a later merge is not in it

    async def mirror(cfg: Any, *, clone: bool = True) -> tuple[str, str]:
        return git_dir, ""

    monkeypatch.setattr(conventions, "history_dir", mirror)
    cfg = SimpleNamespace(git_dir=git_dir, git_branch="main")

    async def read(sha: str, pr: int = 0, head: str = head) -> Any:
        asked = SimpleNamespace(pr_number=pr, head_sha=sha, diff="", files=[])
        repo = _Ledger(head, merged_later=(2,))
        src = await conventions.resolve_source(repo, ORG, NS, cfg, asked)
        return dataclasses.replace(src, head_sha="")

    unknown = await read("f" * 40)
    assert (unknown.source, unknown.post_sha) == ("", "")
    assert await read(later) == unknown and await read(later[:12]) == unknown
    assert await read(squashed, pr=2) == await read("f" * 40, pr=2)
    assert [(await read(sha)).post_sha for sha in (opened, first, squashed)] == [
        opened,
        first,
        squashed,  # no record names the PR: the mirror alone cannot tell a squash
    ]
    assert (await read(opened)).source == "head_sha"
    # at the branch tip, and with nothing indexed, the commit is read
    for unbounded in (later, ""):
        assert (await read(later, head=unbounded)).post_sha == later


@pytest.mark.asyncio
async def test_a_pull_head_that_cannot_be_placed_is_not_read(
    chain: tuple[str, list[str]],
) -> None:
    git_dir, (first, head, later) = chain
    commit_coverage.reset()
    _pull_heads(git_dir, {2: _off_branch(git_dir, first)})

    class _Unread(_State):
        async def merged_past_head(self, org: str, ns: str, pr_number: int) -> bool:
            raise RuntimeError("ledger unread")

    with pytest.raises(RuntimeError):
        await history_bound.pull_head(_Unread(head), ORG, NS, git_dir, "main", 2)


@pytest.mark.asyncio
async def test_a_head_sha_the_store_cannot_place_leaves_the_diff_unknown(
    chain: tuple[str, list[str]], monkeypatch: pytest.MonkeyPatch, caplog: Any
) -> None:
    """`code.conventions` answers when the branch tip, the state or the record read fails
    while it places a `head_sha`. No diff is read, at that commit or at the ledger's merge
    commit in its stead, a note says so, `degraded` names it, and the failure is logged as
    a warning."""
    from server.code.app import conventions
    from server.code.app.index import gitrepo
    from server.observability import degradations

    git_dir, (first, head, _later) = chain
    opened = _off_branch(git_dir, head)

    class _Unread(_Placed):
        def __init__(self, failing: str) -> None:
            super().__init__(head)
            self.failing = failing

        async def pr_facts(self, org: str, ns: str, pr_number: int) -> dict[str, Any]:
            return {"title": "Fix quota", "files": _PATHS, "merge_commit_sha": first}

        async def get_state(self, org: str, ns: str, key: str) -> str:
            if self.failing == "state":
                raise ConnectionError("the store did not answer")
            return await super().get_state(org, ns, key)

        async def merged_past_head(self, org: str, ns: str, pr_number: int) -> bool:
            raise ConnectionError("the store did not answer")

    async def mirror(cfg: Any, *, clone: bool = True) -> tuple[str, str]:
        return git_dir, ""

    async def tips_unread(*a: Any) -> dict[str, str]:
        raise gitrepo.GitError("fatal: bad object refs/heads/main", 128)

    monkeypatch.setattr(conventions, "history_dir", mirror)
    cfg = SimpleNamespace(git_dir=git_dir, git_branch="main")
    asked = SimpleNamespace(pr_number=2, head_sha=opened, diff="", files=[])
    for failing, error, message in (
        ("state", "ConnectionError", "the store did not answer"),
        ("record", "ConnectionError", "the store did not answer"),
        ("ref", "GitError", "bad object"),
    ):
        if failing == "ref":
            monkeypatch.setattr(gitrepo, "ref_tips", tips_unread)
        commit_coverage.reset()
        caplog.clear()
        degradations.begin()
        with caplog.at_level(logging.INFO, logger=conventions.logger.name):
            src = await conventions.resolve_source(_Unread(failing), ORG, NS, cfg, asked)
        assert (src.source, src.post_sha, src.diff.files) == ("ledger", "", {}), failing
        assert src.notes == ["head_sha not placed: diff-dependent rules are unknown"]
        assert degradations.current() == [f"code_index: head_unplaced ({error})"]
        logged = [r for r in caplog.records if r.name == conventions.logger.name]
        assert [r.levelno for r in logged] == [logging.WARNING], failing
        assert message in logged[0].getMessage()


@pytest.mark.asyncio
async def test_an_unchanged_pull_head_is_placed_by_one_git_process(
    chain: tuple[str, list[str]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """A read by `pr_number` places the pull head every time, ahead of the overlay
    cache. One git process reads the pull head and the branch tip, and the mirror is
    asked for an ancestry once per pair of commits, so a head, a branch tip and an
    indexed head that stand still cost that one process. The indexed head and the merge
    record are read every time. A branch that moves is asked again: once it holds the
    head, the head is of a change merged after the indexed head."""
    git_dir, (_first, head, _later) = chain
    commit_coverage.reset()
    opened = _off_branch(git_dir, head)
    _pull_heads(git_dir, {3: opened})

    class _Counted(_Placed):
        records = 0

        async def merged_past_head(self, org: str, ns: str, pr_number: int) -> bool:
            self.records += 1
            return await super().merged_past_head(org, ns, pr_number)

    spawned: list[tuple[Any, ...]] = []
    real = asyncio.create_subprocess_exec

    async def spawn(*argv: Any, **kw: Any) -> Any:
        spawned.append(argv)
        return await real(*argv, **kw)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    repo = _Counted(head)

    async def read() -> str:
        return await history_bound.pull_head(repo, ORG, NS, git_dir, "main", 3)

    assert await read() == opened
    assert len(spawned) == 3, "the two refs, then the head against the indexed head and the tip"
    spawned.clear()
    assert [await read() for _ in range(3)] == [opened] * 3
    assert len(spawned) == 3 and all("for-each-ref" in argv for argv in spawned)
    assert (len(repo.reads), repo.records) == (4, 4)
    _git(Path(git_dir).parent, "update-ref", "refs/heads/main", opened)
    assert await read() == "", "on the branch outside the indexed head"
    assert repo.records == 4, "the mirror alone places a head on the branch"


@local
@pytest.mark.asyncio
async def test_review_comments_read_before_a_time_are_on_prs_merged_before_it() -> None:
    """Every comment was left 90 days ago. Read before a time, a comment counts once it
    was left and its PR merged before that time; change 9, which the ledger lacks, never
    does."""
    repo = _repo(*_head_at(4))

    async def read(before: datetime) -> list[int]:
        return _numbers(
            await repo.review_comments_for(ORG, NS, _PATHS, before=before.replace(tzinfo=None))
        )

    assert await read(_START - timedelta(days=90)) == []
    # change 3 merged after the bound: its review is not yet on record
    assert await read(_merged_at(2) + timedelta(days=1)) == [2]
    assert await read(_START) == [2, 3]
