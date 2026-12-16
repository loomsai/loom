-- Live state of each run begun with run.begin: repository, branch, whether a turn is open,
-- whether a permission prompt or an in-session question waits, what it is doing, when it last
-- did anything. One row per run; every update inserts a new version: run.begin and run.complete
-- take the clock, run.progress and the idle close take the version they read plus one (plus the
-- signal gap for run.progress), so a late update never undoes a begin or a close; signal_seq is
-- the client's stamp of the newest turn or wait change applied (docs/architecture/run-coordination.md). Older builds
-- neither read nor write it. Rows expire 30 days after their last write; reads never rely on the TTL.
-- Granules of 256 rows: every report and begin reads one run by its whole key under FINAL, one
-- granule a part, which at 8192 read 37 times the rows (bench/run_coordination_seed.py --point-reads).
CREATE TABLE IF NOT EXISTS loom.run_state
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String),
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `run_id` String,
    `actor` String DEFAULT '',
    `source_class` LowCardinality(String) DEFAULT 'observed',
    `client` LowCardinality(String) DEFAULT '',
    `repo_id` String DEFAULT '',
    `repo_name` String DEFAULT '',
    `branch` String DEFAULT '',
    `head_sha` String DEFAULT '',
    `base_commit` String DEFAULT '',
    `task_id` String DEFAULT '',
    `task_inbox` String DEFAULT '',
    `status` LowCardinality(String) DEFAULT 'active',
    `closed_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `presence` LowCardinality(String) DEFAULT 'off',
    `turn_open` Nullable(Bool) DEFAULT NULL,
    `turn_changed_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `waiting` LowCardinality(String) DEFAULT '',
    `waiting_since` Nullable(DateTime64(3)) DEFAULT NULL,
    `signal_seq` UInt64 DEFAULT 0,
    `live_signal_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `last_activity_at` DateTime64(3) DEFAULT now64(3),
    `doing` String DEFAULT '',
    `last_action` String DEFAULT '',
    `started_at` DateTime64(3) DEFAULT now64(3),
    `updated_at` DateTime64(3) DEFAULT now64(3),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    INDEX repo_id_bloom_idx repo_id TYPE bloom_filter(0.01) GRANULARITY 1
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, run_id)
TTL toDateTime(updated_at) + toIntervalDay(30)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;
