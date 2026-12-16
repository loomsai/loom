"""The spelling lookup's statements: a whole-namespace read is one key read of the
roll-up, a narrowed read one scan of the caller's own rows."""

from __future__ import annotations

import asyncio
from typing import Any

from server.memory.domain.query_spelling import pick_spellings
from server.memory.domain.search_types import SearchQuery
from server.memory.store.query_spellings import namespace_spelling_rows, spelling_rows


class FakeCH:
    """Records each statement and answers `rows`."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self.rows = rows
        self.statements: list[tuple[str, dict[str, Any]]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.statements.append((" ".join(sql.split()), params))
        return self.rows


def test_a_whole_namespace_lookup_is_one_key_read_of_the_rollup() -> None:
    ch = FakeCH([{"spelling": "DataLakeCatalog", "n": 9}, {"spelling": "datalakecatalog", "n": 2}])
    got = asyncio.run(namespace_spelling_rows(ch, "o", "ns", ["datalakecatalog", "iceberg"]))
    assert got == {"DataLakeCatalog": 9, "datalakecatalog": 2}
    assert pick_spellings(["datalakecatalog"], got) == {"datalakecatalog": "DataLakeCatalog"}
    ((sql, params),) = ch.statements
    assert "FROM loom.memory_spelling_freq" in sql and "memory_embeddings" not in sql
    # The sort key's prefix, so the read is a granule per word whatever the namespace's size.
    assert (
        "WHERE org = {org:String} AND namespace = {ns:String} AND word IN {tokens:Array(String)}"
        in sql
    )
    assert "uniqCombinedMerge(14)(rows_state)" in sql and "GROUP BY spelling" in sql
    assert params == {"org": "o", "ns": "ns", "tokens": ["datalakecatalog", "iceberg"]}


def test_no_word_reads_nothing() -> None:
    ch = FakeCH([])
    assert asyncio.run(namespace_spelling_rows(ch, "o", "ns", [])) == {}
    assert asyncio.run(spelling_rows(ch, _q(user_id="u1"), [])) == {}
    assert ch.statements == []


def _q(**kw: Any) -> SearchQuery:
    return SearchQuery(
        org="o",
        namespace="ns",
        scope="private",
        agent="*",
        embedding_model="m",
        query_vec=[],
        top_k=0,
        **kw,
    )


def test_a_narrowed_lookup_scans_only_the_callers_rows() -> None:
    ch = FakeCH([{"spelling": "DataLakeCatalog", "n": 3}])
    got = asyncio.run(spelling_rows(ch, _q(user_id="u1", session_id="s1"), ["datalakecatalog"]))
    assert got == {"DataLakeCatalog": 3}
    ((sql, params),) = ch.statements
    assert "FROM loom.memory_embeddings AS e FINAL" in sql
    assert "memory_spelling_freq" not in sql
    assert "e.user_id = {user_id:String}" in sql and "e.session_id = {session_id:String}" in sql
    assert (params["user_id"], params["session_id"]) == ("u1", "s1")
    assert params["tokens"] == ["datalakecatalog"]
