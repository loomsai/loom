-- Every committed row of loom.shared, kept: loom.shared holds one current row a key, so
-- a promote over a key and a demote replace what the namespace shared before. A read at
-- a past record time serves the shared copy that was current then from this table
-- (docs/architecture/clickhouse.md). The view copies each inserted row, whichever build
-- wrote it; rows written before this migration are not copied, so the history of a
-- namespace's shared copies starts at its first row here.
--
-- One row a (key, version): rows equal in the sort key collapse, so an insert that is
-- sent twice leaves one. The table holds memory content: an erasure deletes its rows
-- (`shared_versions.delete`), a redaction scrubs them and a refused value removes them
-- with the copy. No TTL: a demote keeps the history of the copy it retires.
CREATE TABLE IF NOT EXISTS loom.shared_versions
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `memory_key` String,
    `value` String,
    `memory_type` LowCardinality(String),
    `confidence` Float32,
    `promoted_from` Array(String),
    `promotion_event` UUID,
    `promoted_from_candidate_id` Nullable(UUID) DEFAULT NULL,
    `promoted_by` String,
    `rationale` String DEFAULT '',
    `promoted_at` DateTime DEFAULT now(),
    `reversible_until` DateTime,
    `superseded_by` Nullable(String),
    `tombstoned_at` Nullable(DateTime),
    `version` UInt64
)
ENGINE = ReplacingMergeTree
PARTITION BY toYYYYMM(promoted_at)
ORDER BY (org, namespace, memory_key, version)
SETTINGS non_replicated_deduplication_window = 1000, index_granularity = 128;

CREATE MATERIALIZED VIEW IF NOT EXISTS loom.shared_versions_mv TO loom.shared_versions
AS SELECT
    org,
    namespace,
    memory_key,
    value,
    memory_type,
    confidence,
    promoted_from,
    promotion_event,
    promoted_from_candidate_id,
    promoted_by,
    rationale,
    promoted_at,
    reversible_until,
    superseded_by,
    tombstoned_at,
    version
FROM loom.shared;
