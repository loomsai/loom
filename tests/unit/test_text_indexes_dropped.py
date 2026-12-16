"""No text index is declared on loom.memory_embeddings. Stem and lemma indexes
keep every granule on real queries, and the content_excerpt_lc one serves too
few queries to pay for its posting lists. The lexical legs need none:
hasAnyTokens evaluates on the columns, which stay. The spelling lookup reads its
own roll-up (loom.memory_spelling_freq) and needs no word column or index here.
loom.memory_evidence carries one, on content_lc, which session search's words
ranking narrows by (server/knowledge/store/session_lexical.py)."""

from __future__ import annotations

from tests.unit.schema_ddl import ddl

DROPPED = (
    "content_excerpt_stem_text",
    "content_excerpt_lemma_text",
    "content_excerpt_text",
    "content_excerpt_cased_text",
    "content_excerpt_plain_text",
)


def test_dump_no_longer_declares_them_and_keeps_the_columns() -> None:
    table = ddl("memory_embeddings")
    for name in DROPPED:
        assert f"INDEX {name} " not in table, f"{name} still declared in schema.sql"
    # The columns the predicate is evaluated on stay; only the posting lists go.
    assert "`content_excerpt_stem` String MATERIALIZED" in table
    assert "`content_excerpt_lemma` String DEFAULT ''" in table
    assert "`content_excerpt_lc` String MATERIALIZED" in table
    assert "TYPE text(" not in table
    assert "`content_excerpt_cased`" not in table and "`content_excerpt_plain`" not in table
    # Merges have nothing to skip.
    assert "content_excerpt_text" not in table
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
