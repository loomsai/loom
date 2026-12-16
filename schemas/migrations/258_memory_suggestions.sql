-- Link and kind suggestions for the rows a coding capture wrote: the jobs the suggestion
-- pass owes, the suggestions it makes, and the suggestions people rejected. None is an
-- edge: no reader of loom.operator_edges sees a suggestion until a person accepts it.
-- Nothing writes to these tables, and no namespace switch is set false, until every live
-- replica runs this migration (`link_suggestions.MIGRATION`): an older replica's erasure
-- has no step for them. All three are erased by `link_suggestions.delete`.

-- One row per coding capture the suggestion pass owes. Ids and line tags only, no memory
-- text. A new version keeps `enqueued_at`, the partition key.
CREATE TABLE IF NOT EXISTS loom.memory_suggestion_jobs
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `run_id` String DEFAULT '-',
    `capture_id` String,
    -- the written rows, at most 40; an id names one identity's row
    `memory_ids` Array(String),
    -- repo:, branch:, lineage:, work:
    `line_tags` Array(String),
    `owner` String DEFAULT '',
    `enqueued_by` String DEFAULT '',
    `capture_origin` String DEFAULT '',
    `read_scope` String DEFAULT '',
    `state` Enum8('owed' = 1, 'running' = 2, 'done' = 3, 'skipped' = 4, 'failed' = 5),
    `skip_reason` LowCardinality(String) DEFAULT '',
    `attempts` UInt8 DEFAULT 0,
    `lease_until` DateTime64(3) DEFAULT toDateTime64(0, 3),
    `suggested` UInt16 DEFAULT 0,
    `tokens_in` UInt32 DEFAULT 0,
    `tokens_out` UInt32 DEFAULT 0,
    `model` LowCardinality(String) DEFAULT '',
    `enqueued_at` DateTime64(3),
    `updated_at` DateTime64(3),
    `version` UInt64
)
ENGINE = ReplacingMergeTree(version)
PARTITION BY toYYYYMMDD(enqueued_at)
ORDER BY (org, namespace, capture_id)
TTL toDateTime(enqueued_at) + toIntervalDay(3)
SETTINGS ttl_only_drop_parts = 1, non_replicated_deduplication_window = 1000;

-- One row per suggestion (fingerprint) in a namespace. Holds model text: erased with the
-- namespace, the session, either end's user, the decider and the capture writers. Every
-- state ages out by TTL; a rejection outlives it in loom.memory_suggestion_rejections.
-- A kind suggestion stores from_key = memory_key and to_key = ''. A new version keeps
-- `first_seen_at`, the partition key.
CREATE TABLE IF NOT EXISTS loom.memory_suggestions
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `fingerprint` FixedString(64),
    -- the first 16 hex of the fingerprint
    `id` String,
    `type` Enum8('kind' = 1, 'link' = 2),
    `state` Enum8('pending' = 1, 'accepted' = 2, 'rejected' = 3, 'dropped' = 4, 'stale' = 5),
    `memory_key` String,
    `memory_id` String,
    `memory_sha256` String,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `suggested_kind` LowCardinality(String) DEFAULT '',
    `suggested_status` LowCardinality(String) DEFAULT '',
    `relation` LowCardinality(String) DEFAULT '',
    `from_key` String DEFAULT '',
    `to_key` String DEFAULT '',
    -- '' for a kind
    `target_key` String DEFAULT '',
    `target_memory_id` String DEFAULT '',
    `target_sha256` String DEFAULT '',
    `target_user_id` String DEFAULT '-',
    `reason` String DEFAULT '',
    `quote` String DEFAULT '',
    `said_by` Enum8('assistant' = 1, 'user' = 2, 'mixed' = 3),
    `owners` Array(String),
    `capture_id` String DEFAULT '',
    `workstream` String DEFAULT '',
    `held` UInt8 DEFAULT 0,
    `model` LowCardinality(String) DEFAULT '',
    `prompt_version` LowCardinality(String) DEFAULT '',
    `first_seen_at` DateTime64(3),
    `suggested_at` DateTime64(3),
    -- suggested_at + 14 days
    `expires_at` DateTime64(3),
    `decided_by` String DEFAULT '',
    `decided_at` Nullable(DateTime64(3)),
    `decision_code` LowCardinality(String) DEFAULT '',
    `decision_note` String DEFAULT '',
    -- never decreases; pending: expires_at + 7 d; any other state: its decision + 30 d
    `retain_until` DateTime64(3),
    `version` UInt64,
    INDEX memory_id_bloom memory_id TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX from_key_bloom from_key TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX to_key_bloom to_key TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX user_bloom user_id TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX target_user_bloom target_user_id TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
PARTITION BY toYYYYMM(first_seen_at)
ORDER BY (org, namespace, fingerprint)
TTL toDateTime(retain_until)
SETTINGS non_replicated_deduplication_window = 1000;

-- One row per rejected suggestion: its pair is not suggested again. The fingerprint and
-- the ends' identities only, no text. Erased with the namespace, either end's user and the
-- session. No partition key (a fingerprint is rejected once) and no TTL.
CREATE TABLE IF NOT EXISTS loom.memory_suggestion_rejections
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `fingerprint` FixedString(64),
    `user_id` String DEFAULT '-',
    `target_user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `decided_at` DateTime64(3),
    `version` UInt64,
    INDEX user_bloom user_id TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX target_user_bloom target_user_id TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, fingerprint)
SETTINGS non_replicated_deduplication_window = 1000;

-- A namespace administrator's switch: false makes no suggestion; NULL = never set (on).
-- `namespace.register` sets it false only once every live replica runs this migration: an
-- older build's rewrite of the row would reset it.
ALTER TABLE loom.namespaces
    ADD COLUMN IF NOT EXISTS `link_suggestions` Nullable(Bool) DEFAULT NULL;
