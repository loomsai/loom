"""The bisect world's tracker answers its reads from what it was given and keeps the scan's
arguments; its window answers its rows or fails; its code index resolves one symbol."""

from __future__ import annotations

import pytest

from server.tracker.domain.errors import TrackerUnavailable
from tests.unit.bisect_world import (
    SRC,
    STATS,
    BisectRepo,
    BisectSource,
    WindowSource,
    issue_record,
    scan_prs,
    window_row,
)


async def test_the_tracker_answers_from_what_it_was_given() -> None:
    issue = issue_record(title="t")
    src = BisectSource(issue, prs=scan_prs(), dirs=["src/x/"], stats=STATS, text="body")
    assert issue["title"] == "t" and issue["clean_on"] == ["26.3"]
    assert await src.items_by_number("o", "q", [106262, 1]) == {106262: issue}
    assert await src.issue_text("o", "q", 106262) == "body"
    assert await src.token_stats("o", "q") == STATS
    assert [d["dir"] for d in await src.component_dirs("o", "q", "SkipIndex")] == ["src/x/"]
    rows = await src.merged_prs_touching("o", "q", [SRC], ["26.5"], patterns=["p"])
    assert [r["pr_number"] for r in rows] == [700, 701]
    assert src.scan is not None and (src.scan["paths"], src.scan["patterns"]) == ([SRC], ["p"])
    assert src.calls == ["items", "vocab", "dirs:SkipIndex:8:1.5"]


async def test_a_tracker_whose_statistics_are_down_raises() -> None:
    with pytest.raises(TrackerUnavailable):
        await BisectSource(issue_record(), stats="down").token_stats("o", "q")


async def test_the_window_answers_its_rows_or_fails() -> None:
    row = window_row(2, "a change", ["src/a.cpp"])
    src = WindowSource([row])
    assert await src.window_prs("o", "q", ["26.8"]) == [row]
    assert src.calls == [(["26.8"], None, None)]
    with pytest.raises(RuntimeError):
        await WindowSource([row], fail=True).window_prs("o", "q", [])


async def test_the_code_index_resolves_one_symbol() -> None:
    repo = BisectRepo()
    assert await repo.symbols_by_name("o", "n", "MergeTreeData::loadDataParts") == [{"path": SRC}]
    assert await repo.symbols_by_name("o", "n", "other") == []
    assert await repo.pr_records_by_number("o", "n", [700]) == {}
