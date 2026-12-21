"""The index definitions of the two tables a search at another time reads.

That search adds no index: it ranks the stored vectors by brute force over the as-of
set and reads the words of each version's text. An index added to, dropped from or
changed on `loom.memory_embeddings` or `loom.memory_versions` can change what
those statements cost. This test requires the exact index definitions so that
each index change prompts another measurement.
"""

from __future__ import annotations

import re
from pathlib import Path

SCHEMA = Path(__file__).resolve().parents[2] / "schemas" / "schema.sql"

EMBEDDINGS = [
    "INDEX entities_skip entities TYPE bloom_filter(0.01) GRANULARITY 4",
    "INDEX conflict_checked_at_skip conflict_checked_at TYPE minmax GRANULARITY 4",
    "INDEX tags_skip tags TYPE bloom_filter(0.01) GRANULARITY 4",
    "INDEX memory_key_ngram memory_key TYPE ngrambf_v1(3, 4096, 2, 0) GRANULARITY 4",
    "INDEX status_skip status TYPE set(8) GRANULARITY 4",
    "INDEX idx_memory_embeddings_source source_resource_id TYPE bloom_filter GRANULARITY 4",
    "INDEX files_skip files TYPE bloom_filter(0.01) GRANULARITY 4",
    "INDEX concepts_skip concepts TYPE bloom_filter(0.01) GRANULARITY 4",
    "INDEX idx_valid_to_minmax valid_to TYPE minmax GRANULARITY 8",
    "INDEX idx_invalid_at_minmax invalid_at TYPE minmax GRANULARITY 8",
    "INDEX version_minmax version TYPE minmax GRANULARITY 1",
    "INDEX embedding_dim_minmax embedding_dim TYPE minmax GRANULARITY 1",
    "INDEX content_excerpt_text content_excerpt_lc TYPE text(tokenizer = splitByNonAlpha) "
    "GRANULARITY 100000000",
    "INDEX content_excerpt_stem_text content_excerpt_stem TYPE text(tokenizer = splitByNonAlpha) "
    "GRANULARITY 100000000",
    "INDEX content_excerpt_lemma_text content_excerpt_lemma "
    "TYPE text(tokenizer = splitByNonAlpha) GRANULARITY 100000000",
]
VERSIONS = [
    "INDEX memory_id_skip memory_id TYPE bloom_filter(0.01) GRANULARITY 4",
    "INDEX memory_key_bloom_idx memory_key TYPE bloom_filter(0.01) GRANULARITY 4",
]


def _indexes(table: str) -> list[str]:
    """The `INDEX` lines of `table`'s CREATE statement, in order."""
    schema = SCHEMA.read_text()
    start = re.search(rf"^CREATE TABLE IF NOT EXISTS {re.escape(table)}\b", schema, re.M)
    assert start is not None, f"{table} is not in schemas/schema.sql"
    body = schema[start.start() :]
    body = body[: body.index("\nENGINE = ")]
    return [line.strip().rstrip(",") for line in body.splitlines() if "INDEX " in line]


def test_no_vector_index_ddl() -> None:
    embeddings = _indexes("loom.memory_embeddings")
    versions = _indexes("loom.memory_versions")
    assert embeddings == EMBEDDINGS
    assert versions == VERSIONS
    for line in (*embeddings, *versions):
        assert "vector_similarity" not in line and "hnsw" not in line.lower(), line
