-- Set while a Postgres holds `loom authority migrate --precopy`'s copy of this
-- deployment's memory (docs/architecture/authority-migration.md). Every replica reads it:
-- while it is set, an erasure and a redaction under the ClickHouse authority also remove
-- what they erase from that copy (`server/core/authority_copy.py`). The first pre-copy
-- writes it before the copy holds any memory, naming the copy's id
-- (`loom.authority_mover_copy` in that Postgres). A plain MergeTree: two first passes
-- that raced keep two rows, which every reader refuses, where a merge would keep one.
-- No tenant data. Older builds do not read it.
CREATE TABLE IF NOT EXISTS loom.authority_copy
(
    `deployment_id` String,
    `copy_id` String,
    `marked_at` DateTime64(3) DEFAULT now64(3)
)
ENGINE = MergeTree
ORDER BY tuple()
SETTINGS non_replicated_deduplication_window = 1000;
