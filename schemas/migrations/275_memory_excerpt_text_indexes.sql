-- Text indexes on loom.memory_embeddings' lowercase, stem and lemma excerpt
-- columns, for memory.search's lexical pool (server/memory/store/lexical_pool.py),
-- whose word match ORs all three: an index on one alone would prune nothing. Merges
-- keep them: the table's exclusion names only embedding_hnsw_idx.
--
-- Metadata only: inserts and merges write the indexes into every new part. Parts
-- written before this file are built out of band with
-- scripts/ops/materialize_partitions.py, a partition at a time, never at boot
-- (docs/operations/upgrades.md). Until then the pool reads those parts whole.
ALTER TABLE loom.memory_embeddings
    ADD INDEX IF NOT EXISTS content_excerpt_text content_excerpt_lc TYPE text(tokenizer = splitByNonAlpha) GRANULARITY 100000000,
    ADD INDEX IF NOT EXISTS content_excerpt_stem_text content_excerpt_stem TYPE text(tokenizer = splitByNonAlpha) GRANULARITY 100000000,
    ADD INDEX IF NOT EXISTS content_excerpt_lemma_text content_excerpt_lemma TYPE text(tokenizer = splitByNonAlpha) GRANULARITY 100000000;
