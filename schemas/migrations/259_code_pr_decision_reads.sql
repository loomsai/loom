-- The merged PR descriptions read-back reads: one row per PR, stripped body and return
-- of that body. The PR history pass queues it; the code_pr_decisions worker reads it,
-- then blanks `title`, `body` and `block_claims`. Kept until the trunk namespace is
-- erased; older builds neither read nor write it.
CREATE TABLE IF NOT EXISTS loom.code_pr_decision_reads
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),          -- the repository's trunk code namespace
    `agent` LowCardinality(String) DEFAULT 'loom-decisions',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `pr_number` UInt32,
    `body_sha256` FixedString(64),               -- of the stripped body
    `requeue` UInt16 DEFAULT 0,                  -- 0, then one more each time the PR returns to this body
    `repo_id` String,
    `title` String DEFAULT '',                   -- '' once read or skipped
    `body` String DEFAULT '' CODEC(ZSTD(3)),     -- stripped; '' once read or skipped
    `block_claims` Array(String) DEFAULT [],     -- outcome and Why lines of an unedited block; [] once read or skipped
    `files` Array(String) DEFAULT [],
    `merged_at` DateTime,
    `author_association` LowCardinality(String) DEFAULT '',
    `forge` LowCardinality(String) DEFAULT '',   -- github | forgejo
    `state` LowCardinality(String) DEFAULT 'queued',  -- queued | read | skipped
    `reason` LowCardinality(String) DEFAULT '',  -- a SkipReason, or the last wait reason
    `attempts` UInt16 DEFAULT 0,
    `queued_at` DateTime64(3),
    `read_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `decisions_written` UInt16 DEFAULT 0,
    `decisions_already_in_block` UInt16 DEFAULT 0,
    `version` UInt64,
    INDEX idx_pr_reads_state state TYPE set(4) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, pr_number, body_sha256, requeue)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;
