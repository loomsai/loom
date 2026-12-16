"""edges_for_symbols(per_match=k) emits `LIMIT k BY <match column>` after the
ORDER BY and before the flat LIMIT, in the direction's own column, and omits
it when unset."""

from __future__ import annotations

from typing import Any

import pytest

from server.code.store.index import CodeRepo


class _StubCH:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        self.calls.append((sql, params or {}))
        return []


def _norm(sql: str) -> str:
    return " ".join(sql.split())


@pytest.mark.asyncio
async def test_per_match_caps_rows_per_matched_symbol_in_the_directions_column() -> None:
    ch = _StubCH()
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    await repo.edges_for_symbols(
        "o", "n", ["s1", "s2"], direction="callees", limit=500, per_match=12
    )
    sql, params = ch.calls[0]
    n = _norm(sql)
    assert (
        "ORDER BY tier DESC, confidence DESC, path, line, to_qualified_name, from_qualified_name, "
        "to_symbol_id, from_symbol_id LIMIT {per_match:UInt32} BY from_symbol_id LIMIT {limit:UInt32}"
        in n
    )
    assert params["per_match"] == 12 and params["limit"] == 500

    await repo.edges_for_symbols("o", "n", ["s1"], direction="callers", per_match=3)
    sql, params = ch.calls[1]
    assert "LIMIT {per_match:UInt32} BY to_symbol_id" in _norm(sql)


@pytest.mark.asyncio
async def test_first_paths_order_their_call_sites_ahead_of_tier_and_confidence() -> None:
    ch = _StubCH()
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    await repo.edges_for_symbols(
        "o", "n", ["s1"], direction="callers", tests_only=True, first_paths=["tests/test_a.py"]
    )
    sql, params = ch.calls[0]
    assert "ORDER BY has({first_paths:Array(String)}, path) DESC, tier DESC, confidence DESC" in (
        _norm(sql)
    )
    assert params["first_paths"] == ["tests/test_a.py"]

    await repo.edges_for_symbols("o", "n", ["s1"], direction="callers", tests_only=True)
    sql, params = ch.calls[1]
    assert "ORDER BY tier DESC, confidence DESC, path, line" in _norm(sql)
    assert "first_paths" not in params and "first_paths" not in sql


@pytest.mark.asyncio
async def test_test_paths_named_reads_the_file_table_for_the_stems_and_their_directories() -> None:
    ch = _StubCH()
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    assert await repo.test_paths_named("o", "n", []) == []
    assert ch.calls == []
    await repo.test_paths_named("o", "n", ["app", "app", "blueprints"])
    sql, params = ch.calls[0]
    assert "FROM loom.code_files FINAL" in sql and "ORDER BY named DESC, path" in _norm(sql)
    assert params["stems"] == ["app", "blueprints"]
    assert params["dirs"] == [
        "app",
        "app_tests",
        "test_app",
        "blueprints",
        "blueprints_tests",
        "test_blueprints",
    ]


@pytest.mark.asyncio
async def test_without_per_match_the_statement_is_unchanged() -> None:
    ch = _StubCH()
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    await repo.edges_for_symbols("o", "n", ["s1"], direction="callers", limit=1000)
    sql, params = ch.calls[0]
    assert " BY " not in _norm(sql).split("ORDER BY")[1]
    assert "per_match" not in params


@pytest.mark.asyncio
async def test_the_order_is_total_so_a_capped_read_is_reproducible() -> None:
    """(tier, confidence, path, line) ties when one call site has several
    callees; the qualified names close the order so LIMIT and LIMIT BY are
    decided by the data, not by merge order — and the two symbol ids close
    it fully: template instantiations of one name at one
    call line tie on every column before them."""
    ch = _StubCH()
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    await repo.edges_for_symbols("o", "n", ["s1"], direction="callees", per_match=3)
    order = _norm(ch.calls[0][0]).split("ORDER BY")[1].split("LIMIT")[0].strip()
    assert order == (
        "tier DESC, confidence DESC, path, line, to_qualified_name, from_qualified_name, "
        "to_symbol_id, from_symbol_id"
    )


@pytest.mark.asyncio
async def test_production_only_leaves_out_test_paths_before_the_limit_in_both_reads() -> None:
    from server.code.domain.index.test_gate import TEST_PATH_PATTERN

    ch = _StubCH()
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    await repo.edges_for_symbols(
        "o", "n", ["s1"], direction="callers", limit=500, production_only=True
    )
    await repo.live_call_misses_for_names("o", "n", ["get"], limit=500, production_only=True)
    for sql, params in ch.calls:
        n = _norm(sql)
        where = n.index("AND NOT match(path, {test_path_pattern:String})")
        assert where < n.index("LIMIT {limit:UInt32}")
        assert params["test_path_pattern"] == TEST_PATH_PATTERN

    with pytest.raises(ValueError):
        await repo.edges_for_symbols(
            "o", "n", ["s1"], direction="callers", tests_only=True, production_only=True
        )
