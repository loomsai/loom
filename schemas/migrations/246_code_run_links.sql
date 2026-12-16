-- Which run produced which commit and which pull request. One row per (repository, PR,
-- run, commit): a row with pr_number 0 is a commit not yet resolved to a PR (state pending)
-- or pushed straight to the trunk (state direct); a row with sha '' marks a PR the run named
-- itself. The PR ledger worker resolves pending rows and writes a newer version of each it
-- moves (state moved). The run's client and presence are copied when a row is written, so
-- linked-run presence needs no read of the expiring run_state. Every version of a key keeps the
-- recorded_at of its first write, so a key's versions share one month's partition and the
-- resolver's 30-day scan reads at most two months. Kept until erasure; older builds neither
-- read nor write it.
CREATE TABLE IF NOT EXISTS loom.code_run_links
(
    `org` LowCardinality(String),
    `repo_id` String,
    `pr_number` UInt32,
    `namespace` LowCardinality(String),
    `run_id` String,
    `sha` String DEFAULT '',
    `agent` LowCardinality(String),
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',
    `source_class` LowCardinality(String) DEFAULT 'asserted',
    `client` LowCardinality(String) DEFAULT '',
    `presence` LowCardinality(String) DEFAULT 'off',
    `repo_name` String DEFAULT '',
    `branch` String DEFAULT '',
    `subject` String DEFAULT '' CODEC(ZSTD(3)),
    `committed_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `state` LowCardinality(String) DEFAULT 'pending',
    `source` LowCardinality(String) DEFAULT '',
    `merged` Bool DEFAULT false,
    `merge_sha` String DEFAULT '',
    `merged_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `recorded_at` DateTime64(3) DEFAULT now64(3),
    `resolved_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    INDEX run_id_bloom_idx run_id TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX sha_bloom_idx sha TYPE bloom_filter(0.01) GRANULARITY 1
)
ENGINE = ReplacingMergeTree(version)
PARTITION BY toYYYYMM(recorded_at)
ORDER BY (org, repo_id, pr_number, namespace, run_id, sha)
SETTINGS index_granularity = 8192, non_replicated_deduplication_window = 1000;
