-- Legal holds: one row per (org, namespace, hold_no), a new version per change.
-- Read by every deleting path through server.knowledge.app.legal_holds.held_set.
-- A target is a source (value: its name) or a document (value: its address); erased_at
-- marks an active hold its namespace's erasure outlived, written scrubbed at its release.
CREATE TABLE IF NOT EXISTS loom.legal_holds
(
    org LowCardinality(String),
    namespace LowCardinality(String),
    hold_no UInt32,
    agent LowCardinality(String) DEFAULT '-',
    user_id String DEFAULT '-',
    session_id String DEFAULT '-',
    state LowCardinality(String),
    reason String,
    targets Array(Tuple(kind LowCardinality(String), value String, source_id String)),
    placed_by String,
    placed_at DateTime64(3, 'UTC'),
    updated_by String DEFAULT '',
    updated_at DateTime64(3, 'UTC') DEFAULT now64(3),
    released_by String DEFAULT '',
    released_at Nullable(DateTime64(3, 'UTC')),
    erased_at Nullable(DateTime64(3, 'UTC')),
    version UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, hold_no)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;
