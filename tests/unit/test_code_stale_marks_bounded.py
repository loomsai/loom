"""An incoming answer reads the namespace's stale marks with a bound: a pass that marked a
whole source tree costs one capped read, not a fetch of every marked path, and the
answer is still a lower bound."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.app.index.packs import _envelope_line
from server.code.app.symbol.coverage import MARKS_UNREAD, _marked_stale
from server.code.store.index import CodeRepo
from server.code.store.index.symbols import STALE_SAMPLE, STALE_SHOWN
from server.observability import degradations

_MARKED_WHOLE = 5000


class _CH:
    """Answers the marks read as ClickHouse would: every mark of a namespace a full pass
    marked, cut at the query's own LIMIT when it has one."""

    def __init__(self, *, fail: bool = False) -> None:
        self.fail = fail
        self.reads: list[tuple[str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.reads.append((sql, dict(params or {})))
        if self.fail:
            raise RuntimeError("down")
        rows = [{"path": f"src/f{i:05d}.cpp"} for i in range(_MARKED_WHOLE)]
        if "LIMIT {limit:UInt32}" in sql:
            return rows[: int((params or {})["limit"])]
        return rows


class _PackRepo(CodeRepo):
    async def call_misses_for_names(self, org: str, ns: str, names: list[str]) -> dict[str, Any]:
        return {}

    async def scip_covered_paths(self, org: str, ns: str, paths: list[str]) -> set[str]:
        return set(paths)


def _assert_bounded(ch: _CH) -> None:
    assert ch.reads
    for sql, params in ch.reads:
        assert "LIMIT {limit:UInt32}" in sql
        assert params["limit"] <= STALE_SAMPLE


@pytest.mark.asyncio
async def test_a_namespace_marked_whole_is_read_with_a_limit() -> None:
    ch = _CH()
    marked = await _marked_stale(CodeRepo(ch), "o", "n")  # type: ignore[arg-type]
    _assert_bounded(ch)
    # one more than the note names, so the note can tell that there are more
    assert len(marked) == STALE_SAMPLE == STALE_SHOWN + 1 == 4
    assert MARKS_UNREAD not in marked


@pytest.mark.asyncio
async def test_the_pack_line_stays_a_lower_bound_over_a_bounded_read() -> None:
    ch = _CH()
    changed = [{"name": "f", "path": "src/a.cpp", "tier": "scip"}]
    line = await _envelope_line(_PackRepo(ch), "o", "n", changed)  # type: ignore[arg-type]
    _assert_bounded(ch)
    assert line == "callers below are lower_bound (scip_stale_files)"


@pytest.mark.asyncio
async def test_a_failed_read_still_counts_as_a_mark_and_is_named() -> None:
    ch = _CH(fail=True)
    degradations.begin()
    assert await _marked_stale(CodeRepo(ch), "o", "n") == {MARKS_UNREAD}  # type: ignore[arg-type]
    assert degradations.current() == ["code_index: stale_marks_unread (RuntimeError)"]
