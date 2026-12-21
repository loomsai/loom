-- The governance outbox where Postgres is not the memory authority: one row per removal or
-- governance change, written as a quorum insert before the change's own writes
-- (server/core/governance_journal.py, docs/architecture/governance-journal.md). Rows hold
-- ids, org-salted person hashes, offsets and filters, never memory content. No TTL, no
-- mutation and no lightweight delete reach the table: rows leave only as whole day
-- partitions, which nothing drops yet.
CREATE TABLE IF NOT EXISTS loom.governance_outbox
(
    `record_id` UUID,
    `committed_at` DateTime64(6) DEFAULT now64(6),
    `org` LowCardinality(String),
    `namespace` String DEFAULT '',
    `kind` LowCardinality(String),                         -- e.g. 'memory.delete', 'erasure.request'
    `effect` Enum8('restrictive' = 1, 'widening' = 2),
    `filed_on` Enum8('namespace' = 1, 'org' = 2, 'deployment' = 3),
    `change_id` String,                                    -- the request id of the change
    `actor` String DEFAULT '',
    `config_generation` String DEFAULT '',                 -- the configuration generation when configuration made the change
    `body` String CODEC(ZSTD(3)),                          -- canonical JSON: ids, org-salted person hashes, offsets, filters; no content
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    INDEX org_bloom org TYPE bloom_filter GRANULARITY 1,
    INDEX record_bloom record_id TYPE bloom_filter GRANULARITY 1
)
ENGINE = MergeTree
PARTITION BY toDate(committed_at)
ORDER BY (committed_at, record_id)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;
