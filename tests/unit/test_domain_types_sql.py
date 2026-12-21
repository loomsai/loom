"""The reads namespace.tune drafts entity types from code with (`code.app.domain_types`).

The candidate read and the use counts take no FINAL and pick each key's newest version
with `argMax(tombstoned_at IS NULL, version)` over the table's full key; the candidates
are ordered schema types first, then records, then by a hash of the key, before the
LIMIT that cuts them; the use counts and the key reread bind at most 800 ids or keys a
statement. The statements' plans are checked against a real ClickHouse in
tests/integration/test_tune_code_drafts.py.
"""

from __future__ import annotations

import re
from typing import Any

import pytest

from server.code.app import domain_types
from server.code.store.index import CodeRepo
from server.code.store.index.edges import USE_COUNT_IDS_MAX
from server.code.store.index.symbols import TYPE_ROW_KEYS_MAX
from tests.unit.ch_fake import RecordingCH

KINDS = dict(
    kinds=("table", "struct", "class"),
    schema_kinds=("table",),
    schema_paths=r"\.sql$",
    record_kinds=("struct",),
    excluded_paths=r"(^|/)tests?/",
)


def _flat(sql: str) -> str:
    return " ".join(sql.split())


def _candidates(n: int) -> list[dict[str, Any]]:
    return [
        {
            "qualified_name": f"pkg::T{i}",
            "symbol_id": f"s{i}",
            "name": f"T{i}",
            "kind": "class",
            "path": "a.py",
        }
        for i in range(n)
    ]


@pytest.mark.asyncio
async def test_the_candidate_read_takes_no_final_and_orders_before_its_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH().install(monkeypatch)
    ch.on("FROM loom.code_symbols", _candidates(2)).on("FROM loom.code_edges", [])
    rows, cut = await domain_types.candidates("o", "code-ns", **KINDS)
    assert cut is False and [r["uses"] for r in rows] == [0, 0]
    (read,) = ch.statements("FROM loom.code_symbols")
    sql = _flat(read.sql)
    assert "FINAL" not in sql
    # The newest version of each full key decides, a tombstone included.
    assert "argMax(tombstoned_at IS NULL, version) AS is_live" in sql
    assert "GROUP BY qualified_name, symbol_id HAVING is_live = 1" in sql
    # Kind, name and path are filtered before the grouping, under the key prefix.
    assert re.search(
        r"WHERE org = \{org:String\} AND namespace = \{ns:String\} AND tier = 'treesitter' "
        r"AND kind IN \{kinds:Array\(String\)\} AND name != '' "
        r"AND NOT match\(path, \{excluded:String\}\) GROUP BY",
        sql,
    )
    # No aggregate takes a column's name, which the WHERE would then read.
    assert not re.search(r"argMax\((name|kind|path), version\) AS (name|kind|path)\b", sql)
    order = sql.index(
        "ORDER BY (kind IN {schema_kinds:Array(String)} OR match(path, {schema:String})) DESC, "
        "kind IN {record_kinds:Array(String)} DESC, cityHash64(qualified_name, symbol_id)"
    )
    assert order < sql.index("LIMIT {lim:UInt32}")
    assert read.params == {
        "org": "o",
        "ns": "code-ns",
        "kinds": ["table", "struct", "class"],
        "schema_kinds": ["table"],
        "schema": r"\.sql$",
        "record_kinds": ["struct"],
        "excluded": r"(^|/)tests?/",
        "lim": domain_types.CANDIDATES_MAX + 1,
    }


@pytest.mark.asyncio
async def test_the_cut_keeps_candidates_max_and_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(domain_types, "CANDIDATES_MAX", 3)
    ch = RecordingCH().install(monkeypatch)
    ch.on("FROM loom.code_symbols", _candidates(4)).on("FROM loom.code_edges", [])
    rows, cut = await domain_types.candidates("o", "code-ns", **KINDS)
    assert cut is True and [r["symbol_id"] for r in rows] == ["s0", "s1", "s2"]
    assert ch.statements("FROM loom.code_symbols")[0].params["lim"] == 4


@pytest.mark.asyncio
async def test_use_counts_read_the_to_symbol_id_prefix_in_batches_of_800(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH().install(monkeypatch)
    n = 2 * USE_COUNT_IDS_MAX + 1
    ch.on("FROM loom.code_symbols", _candidates(n))
    ch.on(
        "FROM loom.code_edges",
        lambda _sql, p: [{"to_symbol_id": i, "uses": 7} for i in p["ids"] if i == "s5"],
    )
    rows, _ = await domain_types.candidates("o", "code-ns", **KINDS)
    assert {r["symbol_id"]: r["uses"] for r in rows if r["uses"]} == {"s5": 7}
    reads = ch.statements("FROM loom.code_edges")
    assert [len(r.params["ids"]) for r in reads] == [USE_COUNT_IDS_MAX, USE_COUNT_IDS_MAX, 1]
    assert sorted(i for r in reads for i in r.params["ids"]) == sorted(f"s{i}" for i in range(n))
    sql = _flat(reads[0].sql)
    assert "FINAL" not in sql
    assert (
        "WHERE org = {org:String} AND namespace = {ns:String} AND tier = 'treesitter' "
        "AND to_symbol_id IN {ids:Array(String)}"
    ) in sql
    # Liveness per full key; one use per using definition outside the excluded paths.
    assert "GROUP BY to_symbol_id, edge_kind, from_symbol_id, path, line HAVING is_live = 1" in sql
    assert "uniqExact(from_symbol_id) AS uses" in sql
    assert "from_symbol_id != to_symbol_id" in sql
    assert "NOT match(path, {excluded:String})" in sql
    assert reads[0].params["kinds"] == ["calls", "uses_type", "inherits", "reads", "writes"]
    assert reads[0].params["excluded"] == r"(^|/)tests?/"


@pytest.mark.asyncio
async def test_one_use_count_read_binds_the_first_800_ids(monkeypatch: pytest.MonkeyPatch) -> None:
    # The candidates batch the ids; the store binds one batch.
    ch = RecordingCH().install(monkeypatch)
    ch.on("FROM loom.code_edges", [])
    ids = ["", *(f"s{i}" for i in range(USE_COUNT_IDS_MAX + 1))]
    assert await CodeRepo().use_counts("o", "code-ns", ids, excluded_paths="x") == {}
    (read,) = ch.statements("FROM loom.code_edges")
    assert read.params["ids"] == ids[1 : USE_COUNT_IDS_MAX + 1]
    assert await CodeRepo().use_counts("o", "code-ns", [""], excluded_paths="x") == {}
    assert len(ch.calls) == 1


@pytest.mark.asyncio
async def test_the_key_reread_is_final_by_key_and_binds_at_most_800_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH().install(monkeypatch)
    keys = [(f"pkg::T{i}", f"s{i}") for i in range(TYPE_ROW_KEYS_MAX + 2)]
    ch.on(
        "FROM loom.code_symbols FINAL",
        lambda _sql, p: [
            {"qualified_name": q, "symbol_id": s, "kind": "table", "path": "a.sql", "doc": ""}
            for q, s in p["keys"]
            if s == "s1"
        ],
    )
    found = await domain_types.confirmed("o", "code-ns", keys)
    assert list(found) == [("pkg::T1", "s1")]
    reads = ch.statements("FROM loom.code_symbols FINAL")
    assert [len(r.params["keys"]) for r in reads] == [TYPE_ROW_KEYS_MAX, 2]
    sql = _flat(reads[0].sql)
    assert (
        "WHERE org = {org:String} AND namespace = {ns:String} AND tier = 'treesitter' "
        "AND (qualified_name, symbol_id) IN {keys:Array(Tuple(String, String))} "
        "AND tombstoned_at IS NULL"
    ) in sql
    assert "leftUTF8(doc_comment, 600) AS doc" in sql


@pytest.mark.asyncio
async def test_no_key_reads_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = RecordingCH().install(monkeypatch)
    assert await domain_types.confirmed("o", "code-ns", []) == {}
    assert ch.calls == []
