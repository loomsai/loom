"""code.catch_up's two statements on clickhouse-local over the production tables: the
merged pull requests after a position, by the pair `(merged_at, pr_number)`, with only
their files inside the scope read back; and the newest stored merged brief of each."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

from server.code.store.index import CodeRepo
from tests.unit import clickhouse_local

pytestmark = pytest.mark.skipif(
    clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed"
)

ORG, NS = "o", "code-o"
AT = datetime(2026, 12, 3, 10, 15)
LATER = datetime(2026, 12, 4, 8, 0)


def _pr(
    number: int,
    at: datetime,
    files: list[str],
    *,
    branch: str = "main",
    ns: str = NS,
    tombstoned: bool = False,
) -> str:
    gone = f"'{at:%Y-%m-%d %H:%M:%S}'" if tombstoned else "NULL"
    return (
        "INSERT INTO loom.code_pr_history (org, namespace, pr_number, title, author, files, "
        f"merged_at, target_branch, tombstoned_at) VALUES ('{ORG}', '{ns}', {number}, "
        f"'Change {number}', 'dev', {files!r}, '{at:%Y-%m-%d %H:%M:%S}', '{branch}', {gone})"
    )


def _ledger(*rows: str) -> CodeRepo:
    return CodeRepo(
        clickhouse_local.LocalCH(
            clickhouse_local.ddl("code_pr_history"),
            clickhouse_local.ddl("code_index_state"),
            _pr(841, AT, ["src/api/a.py", "docs/x.md"]),
            _pr(843, AT, ["src/api/b.py"]),
            _pr(842, AT, ["src/db/c.py"]),
            _pr(850, LATER, ["src/api/a.py", "src/api/sub/d.py", "README.md"]),
            _pr(851, LATER, ["docs/y.md"]),
            _pr(852, LATER, ["src/api/a.py"], branch="26.3"),
            _pr(853, LATER, ["src/api/a.py"], tombstoned=True),
            _pr(854, LATER, ["src/api/a.py"], ns="code-other"),
            *rows,
        )
    )


async def _after(
    repo: CodeRepo,
    *,
    paths: list[str] | None = None,
    dirs: list[str] | None = None,
    since: tuple[datetime, int] = (datetime(2026, 12, 1), 0),
    until: datetime | None = None,
    branch: str = "main",
    limit: int = 50,
) -> list[dict[str, Any]]:
    return await repo.prs_merged_after(
        ORG,
        NS,
        paths=paths or [],
        dirs=dirs or [],
        since_at=since[0],
        since_pr=since[1],
        until_at=until,
        branch=branch,
        limit=limit,
    )


def _listed(rows: list[dict[str, Any]]) -> list[tuple[int, list[str]]]:
    return [(int(r["pr_number"]), list(r["scope_files"])) for r in rows]


async def test_a_folder_lists_the_prs_under_it_oldest_first_with_their_files_there() -> None:
    rows = await _after(_ledger(), dirs=["src/"])
    assert _listed(rows) == [
        (841, ["src/api/a.py"]),
        (842, ["src/db/c.py"]),
        (843, ["src/api/b.py"]),
        (850, ["src/api/a.py", "src/api/sub/d.py"]),
    ]
    assert {k for k in rows[0]} == {"pr_number", "title", "author", "merged_at", "scope_files"}
    # clickhouse-local answers in JSON: a time comes back as text
    assert (rows[0]["merged_at"], rows[0]["title"]) == ("2026-12-03 10:15:00", "Change 841")


async def test_a_file_and_the_whole_repository() -> None:
    repo = _ledger()
    assert [n for n, _ in _listed(await _after(repo, paths=["src/api/a.py"]))] == [841, 850]
    whole = await _after(repo, dirs=[""])
    assert [n for n, _ in _listed(whole)] == [841, 842, 843, 850, 851]
    assert whole[0]["scope_files"] == ["src/api/a.py", "docs/x.md"]


async def test_the_list_starts_after_the_positions_pr_in_its_second() -> None:
    repo = _ledger()
    rows = await _after(repo, dirs=["src/"], since=(AT, 842))
    assert [n for n, _ in _listed(rows)] == [843, 850]
    # a page that ends between two PRs merged in one second loses neither
    first = await _after(repo, dirs=["src/"], limit=2)
    last = first[-1]
    rest = await _after(repo, dirs=["src/"], since=(AT, int(last["pr_number"])))
    assert [n for n, _ in _listed(first + rest)] == [841, 842, 843, 850]


async def test_a_commit_position_starts_after_every_pr_of_its_second() -> None:
    rows = await _after(_ledger(), dirs=["src/"], since=(AT, (1 << 32) - 1))
    assert [n for n, _ in _listed(rows)] == [850]


async def test_until_and_the_branch_bound_the_list() -> None:
    repo = _ledger(_pr(855, LATER, ["src/api/a.py"], branch=""))
    assert [n for n, _ in _listed(await _after(repo, dirs=["src/"], until=AT))] == [841, 842, 843]
    # a row the backfill has not placed matches any branch; another branch's never
    assert [n for n, _ in _listed(await _after(repo, paths=["src/api/a.py"]))] == [841, 850, 855]
    every = await _after(repo, paths=["src/api/a.py"], branch="")
    assert [n for n, _ in _listed(every)] == [841, 850, 852, 855]


async def test_no_scope_lists_nothing() -> None:
    assert await _after(_ledger(), paths=["nowhere.py"]) == []


def _brief(pr: int, note: str, built: str, *, overlay: bool = False, sha: str = "a") -> str:
    payload = {"sections": {"symbols": {"note": note, "rows": [{"fan_in": 3}]}}}
    if overlay:
        payload["overlay"] = True
    return (
        "INSERT INTO loom.code_review_briefs (org, namespace, pr_number, merge_sha, payload, "
        f"built_at) VALUES ('{ORG}', '{NS}', {pr}, '{sha * 40}', "
        f"'{json.dumps(payload)}', '{built}')"
    )


async def test_the_newest_stored_merged_brief_of_each_pr_is_read() -> None:
    repo = CodeRepo(
        clickhouse_local.LocalCH(
            clickhouse_local.ddl("code_review_briefs"),
            _brief(1, "older", "2026-12-01 00:00:00", sha="a"),
            _brief(1, "newer", "2026-12-02 00:00:00", sha="b"),
            _brief(2, "open", "2026-12-03 00:00:00", overlay=True),
            _brief(3, "not asked", "2026-12-03 00:00:00"),
        )
    )
    heads = await repo.review_brief_heads(ORG, NS, [1, 2, 4, 0])
    assert sorted(heads) == [1]
    assert heads[1]["symbols_note"] == "newer"
    assert json.loads(heads[1]["symbol_rows"]) == [{"fan_in": 3}]
    assert await repo.review_brief_heads(ORG, NS, []) == {}
