"""loom.code_contract_facets: its migration, its row builder, its live reads by path, and
its place in the namespace purge. Contract kinds stay out of the test-facet readers.
CH-free."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from server.code.app import coverage
from server.code.domain.contracts import CONTRACT_FACET_KINDS
from server.code.store.index import CLOSEST_KIND_WEIGHTS, CodeRepo, build_row
from server.erasure.store import census
from tests.unit.ch_fake import RecordingCH

MIGRATIONS = Path(__file__).resolve().parents[2] / "schemas" / "migrations"
TABLE = "code_contract_facets"


def _migration() -> str:
    return next(MIGRATIONS.glob(f"*_{TABLE}.sql")).read_text()


def test_the_migration_creates_the_table_keyed_by_kind_and_name() -> None:
    sql = _migration()
    assert f"CREATE TABLE IF NOT EXISTS loom.{TABLE}\n" in sql
    assert "ENGINE = ReplacingMergeTree(version)" in sql
    assert "ORDER BY (org, namespace, facet_kind, name, path, ordinal)" in sql
    assert "non_replicated_deduplication_window = 1000" in sql
    assert re.search(r"INDEX \w+ path TYPE bloom_filter\(0\.01\) GRANULARITY 1", sql)
    assert "TTL" not in sql  # a row lives as long as its file states it


def test_a_tombstone_mirrors_the_row_it_retires() -> None:
    row = build_row(TABLE, org="o", namespace="n", facet_kind="http_call", name="GET /v1/a")
    assert row["version"] > 0 and row["tombstoned_at"] is None
    tomb = CodeRepo.tombstone_of(TABLE, row)
    assert tomb["tombstoned_at"] is not None and tomb["version"] > row["version"]
    assert {k: tomb[k] for k in ("facet_kind", "name", "path", "ordinal", "line")} == {
        k: row[k] for k in ("facet_kind", "name", "path", "ordinal", "line")
    }


async def test_the_live_reads_by_path_send_one_statement_per_100_paths() -> None:
    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        return [
            build_row(TABLE, path=p, facet_kind="http_call", name="GET /x")
            for p in params["paths"][:1]
        ]

    ch = RecordingCH().on(f"FROM loom.{TABLE} FINAL", answer)
    repo = CodeRepo(ch)
    paths = [f"src/f{i:03}.ts" for i in range(250)]
    got = await repo.live_contracts_for_paths("o", "n", paths)

    reads = ch.statements(f"FROM loom.{TABLE}")
    assert [len(s.params["paths"]) for s in reads] == [100, 100, 50]
    for s in reads:
        assert "tombstoned_at IS NULL" in s.sql and "path IN {paths:Array(String)}" in s.sql
        # path is a sort-key column: every version of a key carries it, so exact mode is off
        assert "use_skip_indexes_if_final_exact_mode = 0" in s.sql
        assert (s.params["org"], s.params["ns"]) == ("o", "n")
    assert set(got) == set(paths)
    assert [p for p, rows in got.items() if rows] == ["src/f000.ts", "src/f100.ts", "src/f200.ts"]
    one = await repo.live_contracts_for_path("o", "n", "src/f007.ts")
    assert [r["path"] for r in one] == ["src/f007.ts"]


def test_the_namespace_purge_deletes_the_table() -> None:
    assert f"loom.{TABLE}" in census.CODE_INDEX_TABLES


def test_contract_kinds_stay_out_of_the_test_facet_readers() -> None:
    """`code.tests_for` and the closest-test scoring read loom.code_test_facets; a
    contract kind is never one of theirs."""
    assert CONTRACT_FACET_KINDS.isdisjoint(coverage._FACET_KINDS)
    assert CONTRACT_FACET_KINDS.isdisjoint(CLOSEST_KIND_WEIGHTS)
    assert "http_route" not in CONTRACT_FACET_KINDS  # the server side stays a test facet
