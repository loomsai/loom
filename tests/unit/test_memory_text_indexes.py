"""The text indexes of loom.memory_embeddings and loom.memory_evidence.

loom.memory_embeddings indexes its three lowercase excerpt columns, one index each,
because memory.search's lexical pool ORs a word match over all three
(server/memory/store/lexical_pool.py): an index on one alone prunes nothing. Merges
keep them. The spelling lookup reads its own roll-up (loom.memory_spelling_freq), so
the table holds no word column or index for it. loom.memory_evidence indexes
content_lc, which session search's words ranking narrows by
(server/knowledge/store/session_lexical.py).

A part written before loom.memory_embeddings' indexes lacks them until it is built out of
band, and ops.health's `memory_text_indexes` check warns with the build command."""

from __future__ import annotations

import json
from typing import Any

from server.insights.app import ops as ops_mod
from tests.unit.schema_ddl import ddl

EXCERPT_INDEXES = {
    "content_excerpt_text": "content_excerpt_lc",
    "content_excerpt_stem_text": "content_excerpt_stem",
    "content_excerpt_lemma_text": "content_excerpt_lemma",
}
DROPPED = ("content_excerpt_cased_text", "content_excerpt_plain_text")


def test_each_excerpt_column_has_a_text_index_that_merges_keep() -> None:
    table = ddl("memory_embeddings")
    for name, column in EXCERPT_INDEXES.items():
        assert f"INDEX {name} {column} TYPE text(tokenizer = splitByNonAlpha) " in table, name
    assert table.count("TYPE text(") == len(EXCERPT_INDEXES)
    assert "`content_excerpt_stem` String MATERIALIZED" in table
    assert "`content_excerpt_lemma` String DEFAULT ''" in table
    assert "`content_excerpt_lc` String MATERIALIZED" in table
    # Built in merges: the exclusion names only the vector graph.
    assert "exclude_materialize_skip_indexes_on_merge = 'embedding_hnsw_idx'" in table


def test_the_spelling_columns_and_indexes_stay_dropped() -> None:
    table = ddl("memory_embeddings")
    for name in DROPPED:
        assert f"INDEX {name} " not in table, f"{name} still declared in schema.sql"
    assert "`content_excerpt_cased`" not in table and "`content_excerpt_plain`" not in table
    # The last INDEX line closes the column list without a trailing comma.
    body = table[: table.index("\n)\nENGINE")]
    last = [ln for ln in body.splitlines() if ln.strip()][-1].rstrip()
    assert last.startswith("    INDEX ") and not last.endswith(","), last


def test_memory_evidence_indexes_content_lc_alone() -> None:
    table = ddl("memory_evidence")
    assert "`content_lc` String MATERIALIZED lowerUTF8(content)" in table
    index = "INDEX content_lc_text content_lc TYPE text(tokenizer = splitByNonAlpha)"
    # The one text index; the other index is the session erasure's bloom filter.
    assert index in table and table.count("TYPE text(") == 1
    assert "INDEX session_id_bloom session_id TYPE bloom_filter(0.01)" in table
    # Built in merges: an excluded index would cover only unmerged parts.
    assert "content_lc_text" not in table[table.index("\nSETTINGS ") :]


class _ProbeCH:
    """Each index's probe keeps `lacking[index]` parts past it."""

    def __init__(self, lacking: dict[str, int] | None = None, fails: bool = False) -> None:
        self.lacking, self.fails = lacking or {}, fails

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        if self.fails:
            raise RuntimeError("EXPLAIN is not allowed")
        index = next(n for n, column in EXCERPT_INDEXES.items() if f"({column}," in sql)
        skip = {"Type": "Skip", "Name": index, "Selected Parts": self.lacking.get(index, 0)}
        plan = [{"Plan": {"Node Type": "ReadFromMergeTree", "Indexes": [skip]}}]
        return [{"explain": json.dumps(plan)}]


async def test_the_health_check_probes_every_excerpt_index() -> None:
    assert ops_mod.MEMORY_TEXT_INDEXES == EXCERPT_INDEXES
    assert all(f"--index {n}" in ops_mod.MEMORY_TEXT_BUILD_COMMAND for n in EXCERPT_INDEXES)
    check = await ops_mod._memory_text_index_check(_ProbeCH())
    assert (check.name, check.status, check.repair) == ("memory_text_indexes", "ok", "")


async def test_an_old_part_without_an_index_warns_with_the_build_command() -> None:
    check = await ops_mod._memory_text_index_check(_ProbeCH({"content_excerpt_stem_text": 2}))
    assert check.status == "warn" and "content_excerpt_stem_text (2)" in check.detail
    assert check.data["parts_lacking"] == {
        "content_excerpt_text": 0,
        "content_excerpt_stem_text": 2,
        "content_excerpt_lemma_text": 0,
    }
    assert ops_mod.MEMORY_TEXT_BUILD_COMMAND in check.repair


async def test_a_probe_that_fails_is_a_fail_check() -> None:
    check = await ops_mod._memory_text_index_check(_ProbeCH(fails=True))
    assert (check.name, check.status) == ("memory_text_indexes", "fail")
