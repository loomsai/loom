-- A chunk's length in words, as a column (docs/architecture/clickhouse.md).
--
-- loom.chunks.doc_len: the number of `splitByNonAlpha` runs of the chunk's lower-cased
-- context and text, the document length the lexical leg scores with. The corpus
-- statistics average this column and read no text.
--
-- The column is MATERIALIZED: no writer names it, so a build that predates it inserts
-- as before and ClickHouse computes it. A part written before this migration computes
-- it on read, from the two text columns, until a merge writes it.
ALTER TABLE loom.chunks
    ADD COLUMN IF NOT EXISTS `doc_len` UInt32
    MATERIALIZED length(splitByNonAlpha(context_lc)) + length(splitByNonAlpha(content_lc));
