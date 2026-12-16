"""code.history pages back through a file's merged PRs: `limit` up to 50, `offset` to
skip the newest ones. The order is total (merge time, then PR number), so pages that
follow each other neither repeat nor leave out a PR merged in the same second as
another. The ledger read runs real SQL on clickhouse-local."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from server.code.api.models_history import CodeHistoryInput
from server.code.store.index import CodeRepo
from tests.unit import clickhouse_local

ORG, NS = "o", "n"
# PRs 3, 4 and 5 merged in the same second, written 4, 5, 3: their insert order, its
# reverse and PR-number order all differ from the newest-first 5, 4, 3. 6 touched
# another file.
_MERGED = {1: "01:00:00", 2: "02:00:00", 3: "03:00:00", 4: "03:00:00", 5: "03:00:00"}
_WRITTEN = (4, 5, 3, 2, 1)


def _pr(number: int, at: str, files: list[str]) -> str:
    return (
        "INSERT INTO loom.code_pr_history (org, namespace, pr_number, title, files, "
        f"merged_at) VALUES ('{ORG}', '{NS}', {number}, 'PR {number}', {files!r}, "
        f"'2026-06-01 {at}')"
    )


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.asyncio
async def test_pages_cover_every_pr_of_the_file_once_newest_first() -> None:
    repo = CodeRepo(
        clickhouse_local.LocalCH(
            clickhouse_local.ddl("code_pr_history"),
            clickhouse_local.ddl("code_index_state"),
            *(_pr(n, _MERGED[n], ["a.py"]) for n in _WRITTEN),
            _pr(6, "06:00:00", ["b.py"]),
        )
    )
    pages = [
        [
            int(r["pr_number"])
            for r in await repo.pr_history_for(ORG, NS, paths=["a.py"], limit=2, offset=o)
        ]
        for o in (0, 2, 4, 6)
    ]
    assert pages == [[5, 4], [3, 2], [1], []]


def test_limit_reaches_50_and_offset_stays_within_0_to_10000() -> None:
    assert CodeHistoryInput(path="a.py", limit=50, offset=10_000).offset == 10_000
    for bad in ({"limit": 51}, {"offset": -1}, {"offset": 10_001}):
        with pytest.raises(ValidationError):
            CodeHistoryInput(path="a.py", **bad)


def test_offset_is_refused_with_numbers() -> None:
    """A numbers lookup answers in one page of up to `limit` PRs: an offset would be
    dropped, and a pager waiting for an empty page would never get one."""
    assert CodeHistoryInput(numbers=[7], offset=0).numbers == [7]
    with pytest.raises(ValidationError, match="raise limit instead"):
        CodeHistoryInput(numbers=[7], offset=5)
