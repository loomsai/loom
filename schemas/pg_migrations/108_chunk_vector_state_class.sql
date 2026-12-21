-- The vector class a state row's slot belongs to, as the ClickHouse table
-- loom.chunk_vector_state holds it (server/core/vectors/index/classes.py). Rows written
-- before it, and rows a writer that names no class writes, are the documents class's. A
-- class word, no content.
ALTER TABLE loom.chunk_vector_state
    ADD COLUMN IF NOT EXISTS vector_class text COLLATE "C" NOT NULL DEFAULT 'documents';
