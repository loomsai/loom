-- The state of a namespace's document vector index (docs/architecture/clickhouse.md).
--
-- loom.chunk_vector_state holds at most three rows per namespace, one per slot, and
-- each slot has one kind of writer, so no writer overwrites another's fact:
--   method  the namespace's document vector search method, 'brute_force' or 'hnsw'
--   reset   a request to build the index again from an empty partition; `detail`
--           holds the reason
--   build   what an index build did; `detail` holds when its last fill statement
--           started
--
-- `written_at` is the row's version: the newest row of a slot wins (ReplacingMergeTree,
-- read FINAL). A reset takes the later of the clock of the ClickHouse replica that runs
-- its insert and one millisecond after the slot's newest row, so the resets of a
-- namespace order as they were written where that statement's sequentially consistent
-- read sees every acknowledged insert (ClickHouse Cloud and a single server). Rows of
-- two slots written on two replicas order by those replicas' clocks.
--
-- The rows hold namespace names, a method word, counters and a cursor that is a copy
-- of a loom.chunks key: no chunk text and no vector. A namespace erasure deletes them.
CREATE TABLE IF NOT EXISTS loom.chunk_vector_state
(
    `org`        LowCardinality(String),
    `namespace`  String,
    `slot`       LowCardinality(String),
    `value`      String DEFAULT '',
    `detail`     String DEFAULT '{}',
    `actor`      String DEFAULT '',
    `written_at` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(written_at)
ORDER BY (org, namespace, slot)
SETTINGS index_granularity = 64, non_replicated_deduplication_window = 1000;
