-- One row per check a run reported (a test or lint command and its result), keyed by the
-- client's check id so a replayed report stores one row. Evidence: kept until erasure or
-- namespace deletion, with no TTL. Partitioned by the month the check ran, which the server
-- clamps to the last 30 days, so a report writes only to recent partitions. A read of one
-- run reads about one granule in each part, and partitions never merge with each other,
-- so its cost grows with the months kept: granules hold 1024 rows, not 8192. Older builds
-- neither read nor write it.
CREATE TABLE IF NOT EXISTS loom.run_checks
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String),
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `run_id` String,
    `check_id` String,
    `actor` String DEFAULT '',
    `source_class` LowCardinality(String) DEFAULT 'observed',
    `name` LowCardinality(String),
    `command` String DEFAULT '' CODEC(ZSTD(3)),
    `result` LowCardinality(String),
    `summary` String DEFAULT '' CODEC(ZSTD(3)),
    `requirement` String DEFAULT '',
    `source` LowCardinality(String) DEFAULT 'agent',
    `subagent` String DEFAULT '',
    `ran_at` DateTime64(3),
    `duration_ms` UInt32 DEFAULT 0,
    `recorded_at` DateTime64(3) DEFAULT now64(3),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
PARTITION BY toYYYYMM(ran_at)
ORDER BY (org, namespace, run_id, check_id)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;
