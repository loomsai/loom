-- Two word columns on loom.memory_embeddings, each with a text index, for
-- memory.search's spelling lookup (server/memory/store/query_spellings.py).
--
-- content_excerpt_cased holds the lowercase form of each alphabetic word of
-- four or more letters the row writes with a capital past the first letter
-- (`DataLakeCatalog`, `JSON`): the spellings the lookup may pick.
-- content_excerpt_plain holds the row's other such words, written in
-- lowercase or with only a leading capital: the spellings it counts as
-- plain. The `{4,}` is MIN_WORD_LEN in server/memory/domain/query_spelling.py.
-- An identifier part such as DATA in DATA_DIR is no word of its own, so it
-- adds nothing to either posting list.
--
-- Metadata only: inserts and merges write both columns and both indexes into
-- every new part. Parts written before this file are built out of band with
-- scripts/ops/materialize_partitions.py, a partition at a time, never at boot
-- (docs/operations/upgrades.md). Until then the lookup reads them through its
-- substring PREWHERE, under its row bound.
ALTER TABLE loom.memory_embeddings
    ADD COLUMN IF NOT EXISTS content_excerpt_cased String MATERIALIZED arrayStringConcat(arrayDistinct(arrayMap(w -> lower(w), arrayFilter(w -> substring(w, 2) != lower(substring(w, 2)), extractAll(content_excerpt, '\\b[A-Za-z]{4,}\\b')))), ' ') CODEC(ZSTD(3)),
    ADD COLUMN IF NOT EXISTS content_excerpt_plain String MATERIALIZED arrayStringConcat(arrayDistinct(arrayMap(w -> lower(w), arrayFilter(w -> substring(w, 2) = lower(substring(w, 2)), extractAll(content_excerpt, '\\b[A-Za-z]{4,}\\b')))), ' ') CODEC(ZSTD(3));
ALTER TABLE loom.memory_embeddings
    ADD INDEX IF NOT EXISTS content_excerpt_cased_text content_excerpt_cased TYPE text(tokenizer = splitByNonAlpha) GRANULARITY 100000000,
    ADD INDEX IF NOT EXISTS content_excerpt_plain_text content_excerpt_plain TYPE text(tokenizer = splitByNonAlpha) GRANULARITY 100000000;
