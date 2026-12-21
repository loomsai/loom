"""The change-history rows a person preview lists by the person's code-host logins, on
clickhouse-local against the production table definitions: the person's merged change, its
review comments, their issue and the change's read-back rows (selected by its number), and
nothing of another author's change; a merged change's item row is not listed twice; a
tombstoned row is not listed, nor a namespace holding only tombstoned rows of theirs, nor
one that is not among the repository namespaces bound, and each spelling of a login a
namespace's rows hold is answered; the rows past the bound are counted; every login is
bound.
Skips without the `clickhouse` binary."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.store.index import CodeRepo
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

TABLES = ("code_pr_history", "code_pr_reviews", "code_gh_items", "code_pr_decision_reads")


def _history(
    number: int, author: str, merged: str, *, ns: str = "code-app", gone: bool = False
) -> str:
    tomb = f"'{merged}'" if gone else "NULL"
    return (
        "INSERT INTO loom.code_pr_history (org, namespace, pr_number, title, author, merged_at, "
        f"tombstoned_at, version) VALUES ('acme', '{ns}', {number}, 'title', '{author}', "
        f"'{merged}', {tomb}, 1)"
    )


def _review(number: int, comment: int, author: str, at: str) -> str:
    return (
        "INSERT INTO loom.code_pr_reviews (org, namespace, pr_number, comment_id, path, author, "
        f"body, comment_created_at, version) VALUES ('acme', 'code-app', {number}, {comment}, "
        f"'src/a.py', '{author}', 'body', '{at}', 1)"
    )


def _item(number: int, author: str, opened: str, *, is_pr: bool = False) -> str:
    return (
        "INSERT INTO loom.code_gh_items (org, namespace, number, is_pr, author, title, opened_at, "
        f"updated_at, version) VALUES ('acme', 'code-app', {number}, {str(is_pr).lower()}, "
        f"'{author}', 'title', '{opened}', '{opened}', 1)"
    )


def _read_back(number: int, queued: str, requeue: int = 0) -> str:
    return (
        "INSERT INTO loom.code_pr_decision_reads (org, namespace, pr_number, body_sha256, "
        "requeue, repo_id, title, body, merged_at, queued_at, version) VALUES ('acme', "
        f"'code-app', {number}, '{'a' * 64}', {requeue}, 'r1', 'title', 'body', '{queued}', "
        f"'{queued}', 1)"
    )


def _repo(*rows: str) -> CodeRepo:
    return CodeRepo(LocalCH(*(ddl(t) for t in TABLES), *rows))  # type: ignore[arg-type]


def _listed(rows: list[Any]) -> list[tuple[int, str, str]]:
    return [(int(r["number"]), r["row_kind"], str(r["time"])) for r in rows]


async def test_the_logins_rows_and_their_changes_read_backs_newest_first() -> None:
    repo = _repo(
        _history(7, "Octo-Ana", "2026-11-03 10:00:00"),
        _history(8, "ben", "2026-11-04 10:00:00"),
        _review(8, 1, "octo-ana", "2026-11-05 09:00:00"),
        _review(8, 2, "ben", "2026-11-05 09:30:00"),
        _item(12, "octo-ana", "2026-11-01 08:00:00"),
        _item(7, "octo-ana", "2026-11-02 08:00:00", is_pr=True),
        _item(13, "octo-ana", "2026-11-06 08:00:00", is_pr=True),
        _read_back(7, "2026-11-03 10:05:00"),
        _read_back(7, "2026-11-03 11:05:00", requeue=1),
        _read_back(8, "2026-11-04 10:05:00"),
    )
    rows, more = await repo.rows_by_author("acme", "code-app", ["octo-ana"], limit=10)
    assert _listed(rows) == [
        (13, "change", "2026-11-06 08:00:00"),  # an unmerged change: its item row
        (8, "review_comment", "2026-11-05 09:00:00"),
        (7, "read_back", "2026-11-03 11:05:00"),
        (7, "read_back", "2026-11-03 10:05:00"),
        (7, "change", "2026-11-03 10:00:00"),  # its item row is not listed again
        (12, "issue", "2026-11-01 08:00:00"),
    ]
    assert more == 0


async def test_a_tombstoned_change_and_another_namespace_list_nothing() -> None:
    repo = _repo(
        _history(7, "octo-ana", "2026-11-03 10:00:00", gone=True),
        _history(9, "octo-ana", "2026-11-03 10:00:00", ns="code-other"),
        _read_back(7, "2026-11-03 10:05:00"),
    )
    assert await repo.rows_by_author("acme", "code-app", ["octo-ana"], limit=10) == ([], 0)
    assert await repo.rows_by_author("acme", "code-app", [" "], limit=10) == ([], 0)


async def test_past_the_bound_the_rest_are_counted() -> None:
    repo = _repo(
        *(_review(7, i, "octo-ana", f"2026-11-03 10:{i:02d}:00") for i in range(5)),
    )
    rows, more = await repo.rows_by_author("acme", "code-app", ["octo-ana"], limit=2)
    assert [r["time"] for r in rows] == ["2026-11-03 10:04:00", "2026-11-03 10:03:00"]
    assert more == 3


async def test_the_namespaces_holding_a_logins_rows_within_a_view_and_its_spellings() -> None:
    repo = _repo(
        _history(7, "Octo-Ana", "2026-11-03 10:00:00"),
        _history(8, "octo-ana", "2026-11-03 10:00:00"),
        _history(9, "octo-ana", "2026-11-03 10:00:00", ns="code-other"),
        _history(10, "ben", "2026-11-03 10:00:00", ns="code-ben"),
        # A namespace whose rows by the login are all tombstoned holds none of theirs.
        _history(11, "OCTO-ANA", "2026-11-03 10:00:00", ns="code-gone", gone=True),
        # A namespace that is no repository of the code host's is never read.
        _history(12, "octo-ana", "2026-11-03 10:00:00", ns="code-forge"),
    )
    repositories = ["code-app", "code-ben", "code-gone", "code-other"]
    found = await repo.authors_by_namespace("acme", repositories, ["octo-ANA"], limit=10)
    assert found == {"code-app": ["Octo-Ana", "octo-ana"], "code-other": ["octo-ana"]}
    view = " AND NOT has({ns_hidden:Array(String)}, namespace)"
    hidden = await repo.authors_by_namespace(
        "acme",
        repositories,
        ["octo-ana"],
        limit=10,
        where=view,
        params={"ns_hidden": ["code-other"]},
    )
    assert list(hidden) == ["code-app"]
    one = await repo.authors_by_namespace("acme", repositories, ["octo-ana"], limit=1)
    assert list(one) == ["code-app"]
    assert await repo.authors_by_namespace("acme", [], ["octo-ana"], limit=10) == {}
