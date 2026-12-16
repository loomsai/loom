-- loom.memory_user_corrections: one row per user turn a session capture examined ('turn'), per
-- user correction found in one ('correction'), and per offer decision ('decline', 'accept')
-- (docs/features/memory/user-corrections.md). Not memory: no read serves a row as a fact.
-- Raw session text (excerpt) is erased with loom.memory_evidence (raw_evidence.delete).
-- session_id is also the Conversations thread id of the turn.
-- The recorder writes a row only once every live replica runs this migration
-- (`user_corrections.MIGRATION`): an older replica's erasure has no step for the table.
CREATE TABLE IF NOT EXISTS loom.memory_user_corrections
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `run_id` String DEFAULT '',
    `kind` Enum8('turn' = 1, 'correction' = 2, 'decline' = 3, 'accept' = 4),
    `author` String,
    `group_key` String DEFAULT '',
    `event_id` String,
    `observed_at` DateTime64(3),
    `subject` String DEFAULT '',
    `claim` String DEFAULT '',
    `instruction` String DEFAULT '',
    `excerpt` String DEFAULT '',
    `msg_id` String DEFAULT '',
    `evidence_id` String DEFAULT '',
    `memory_key` String DEFAULT '',
    `memory_sha256` String DEFAULT '',
    `served` UInt8 DEFAULT 0,
    `stated_key` String DEFAULT '',
    `repo_tag` String DEFAULT '',
    `actor` String DEFAULT '',
    `source_class` LowCardinality(String) DEFAULT 'derived',
    `dismissed` UInt8 DEFAULT 0,
    `dismissed_by` String DEFAULT '',
    `version` UInt64,
    INDEX memory_key_bloom_idx memory_key TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX user_id_bloom_idx user_id TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
PARTITION BY toYYYYMM(observed_at)
ORDER BY (org, namespace, kind, author, event_id)
SETTINGS non_replicated_deduplication_window = 1000;

-- A namespace administrator's switch: false records no user correction in the namespace;
-- NULL = never set (counted). `namespace.register` sets it only once every live replica runs
-- this migration: an older build's rewrite of the row would reset it.
ALTER TABLE loom.namespaces
    ADD COLUMN IF NOT EXISTS `user_corrections` Nullable(Bool) DEFAULT NULL;
