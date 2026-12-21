-- The vector class a state row's slot belongs to (server/core/vectors/index/classes.py), so
-- a status or report read filters one class without parsing slot names. Rows written
-- before it, and rows a build that does not know the column writes, are the documents
-- class's. A class word, no content. The writers of a slot of another class wait until
-- every live replica runs this file (METHOD_SLOTS_MIGRATION).
ALTER TABLE loom.chunk_vector_state
    ADD COLUMN IF NOT EXISTS vector_class LowCardinality(String) DEFAULT 'documents' AFTER namespace;
