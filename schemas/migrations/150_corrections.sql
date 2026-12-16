-- Corrections (docs/architecture/corrections.md).
--
-- A correction is the record of one investigation of doubtful shared knowledge: what a
-- host was asked to look at, the revision of each input it read, under whose identity
-- and within which limits. One row per correction version: the open writes version 1
-- and each change the next version of the whole row, read with FINAL. `inputs` holds
-- references with the revision and content hash read, never the text they point at;
-- `people` holds the persons the row rests on, whom a user erasure matches under any of
-- the user's spellings, and `decided_by` the folded person who cancelled, accepted or
-- rejected it. Each version carries the `actor` and `source_class` the server stamped on
-- the write that made it.
-- No row exists before this build, and an older build does not read this table.
CREATE TABLE IF NOT EXISTS loom.corrections
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `correction_id` String,
    `version` UInt64,
    `attempt` UInt32,
    `opened_by` String,
    `people` Array(String) DEFAULT [],
    `report_ids` Array(String) DEFAULT [],
    `run_id` String DEFAULT '',
    `inputs` String,
    `limits` String,
    `max_idle_s` UInt32,
    `state` LowCardinality(String),
    `result` LowCardinality(String) DEFAULT '',
    `reason` String DEFAULT '',
    `stages` String DEFAULT '[]',
    `cost_usd` Float64 DEFAULT 0,
    `plan` String DEFAULT '',
    `plan_sha256` String DEFAULT '',
    `plan_state` LowCardinality(String) DEFAULT '',
    `plan_items` UInt8 DEFAULT 0,
    `applied_items` UInt8 DEFAULT 0,
    `outcomes` String DEFAULT '[]',
    `decided_by` String DEFAULT '',
    `decision_reason` String DEFAULT '',
    `actor` String DEFAULT '',
    `source_class` LowCardinality(String) DEFAULT '',
    `opened_at` DateTime64(3, 'UTC'),
    `updated_at` DateTime64(3, 'UTC') DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, correction_id)
SETTINGS non_replicated_deduplication_window = 1000;
