"""The configured candidate limit reaches the test-link reader."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from server.code.app.symbol import test_links
from server.code.store.index import CodeRepo
from server.settings.catalog import CodeSettings
from tests.unit import clickhouse_local


def test_neighbor_default_preserves_the_candidate_limit() -> None:
    assert CodeSettings().code_test_neighbor_rows == 200


def test_neighbor_limit_accepts_the_query_parameter_maximum() -> None:
    limit = 2**32 - 1
    assert CodeSettings(code_test_neighbor_rows=limit).code_test_neighbor_rows == limit


@pytest.mark.parametrize("limit", [0, -1, 2**32])
def test_neighbor_limit_rejects_values_outside_the_query_parameter(limit: int) -> None:
    with pytest.raises(ValidationError):
        CodeSettings(code_test_neighbor_rows=limit)


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 7, 200])
@pytest.mark.parametrize("walk_only", [False, True])
async def test_definition_links_reads_the_configured_limit(
    monkeypatch: pytest.MonkeyPatch, limit: int, walk_only: bool
) -> None:
    monkeypatch.setattr(test_links.settings, "code_test_neighbor_rows", limit)
    repo = SimpleNamespace(functions_for_paths=AsyncMock(return_value=[]))
    linked = test_links.Links()
    read_links = AsyncMock(return_value=linked)
    monkeypatch.setattr(test_links, "link_tests", read_links)
    row = {"path": "src/model.py", "symbol_id": "model", "kind": "function"}

    found, paths, actual = await test_links.definition_links(
        repo, "org", "ns", [row], depth=2, walk_only=walk_only
    )

    assert found == [row]
    assert paths == ["src/model.py"]
    assert actual is linked
    read_links.assert_awaited_once_with(
        repo,
        "org",
        "ns",
        [row],
        [row],
        depth=2,
        read_limit=test_links.READ_LIMIT,
        neighbors=limit,
        walk_only=walk_only,
        others=[],
    )


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
@pytest.mark.asyncio
async def test_the_neighbour_read_binds_one_row_past_the_largest_setting() -> None:
    """At an older commit `code.test_gate` reads one neighbour past the setting, so at its
    largest value the read's limit is 2**32, one past what a UInt32 holds."""
    repo = CodeRepo(
        clickhouse_local.LocalCH(
            clickhouse_local.ddl("code_edges"),
            "INSERT INTO loom.code_edges (org, namespace, tier, edge_kind, to_symbol_id, "
            "from_symbol_id, path, line) VALUES "
            "('o', 'n', 'treesitter', 'calls', 's1', 't1', 'tests/test_a.py', 3)",
        )
    )
    limit = CodeSettings(code_test_neighbor_rows=2**32 - 1).code_test_neighbor_rows + 1
    rows = await repo.test_files_calling("o", "n", {"s1": "pkg.f"}, limit=limit)
    assert [(r["path"], int(r["callees"])) for r in rows] == [("tests/test_a.py", 1)]
