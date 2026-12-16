-- A source's retention controls and the changes that delete its stored documents
-- (docs/architecture/source-governance.md). Rows hold per-source settings and admin
-- subjects, never document content. They live beside loom.knowledge_sources and not in its
-- options_json, which a build that does not know a key rewrites without it. A build
-- before this file has no op for the tables, and writes are refused until every live
-- replica runs it (SOURCE_CONTROLS_MIGRATION).
CREATE TABLE IF NOT EXISTS loom.knowledge_source_controls
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_name` LowCardinality(String),
    `source_id` UUID,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `retention_days` UInt16 DEFAULT 0,
    -- '' until a call sends one: the kind's default (discussions on gdrive, all elsewhere)
    `retention_scope` LowCardinality(String) DEFAULT '',
    `follow_store` UInt8 DEFAULT 0,
    `recording_links` UInt8 DEFAULT 0,
    `optout_reaction` String DEFAULT '',
    `updated_by` String DEFAULT '',
    `updated_at` DateTime64(3, 'UTC') DEFAULT now64(3),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, source_name)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;

-- A change that deletes a source's stored documents: pending for an hour after its
-- confirm, then applied or cancelled. Ids (pc_<n>, unique in the namespace), counts by
-- item type, the values before and after, and who confirmed it.
CREATE TABLE IF NOT EXISTS loom.knowledge_source_changes
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_name` LowCardinality(String),
    `source_id` UUID,
    `change_id` String,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    -- retention | rule | store_check
    `cause` LowCardinality(String),
    `rule_id` String DEFAULT '',
    -- pending | cancelled | applied
    `state` LowCardinality(String),
    `deletes_at` DateTime64(3, 'UTC'),
    `documents` UInt32,
    `by_type` String DEFAULT '{}',
    `previous` String DEFAULT '{}',
    `next` String DEFAULT '{}',
    `confirmed_by` String,
    `created_at` DateTime64(3, 'UTC') DEFAULT now64(3),
    `changed_at` DateTime64(3, 'UTC') DEFAULT now64(3),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, source_name, change_id)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;

-- Items a source read once to learn what they are, kept out and did not write: a Drive
-- file found to be a Meet export past retention. Ids, item times and reasons only, never
-- a title, topic or participant. The next listing skips the item without a fetch while
-- its item time is unchanged. Rows expire after 90 days: the item is then read once more
-- and recorded again, and a removed source's rows leave on their own.
CREATE TABLE IF NOT EXISTS loom.knowledge_source_kept_items
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_name` LowCardinality(String),
    `source_id` UUID,
    `item_id` String,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `item_time` DateTime64(3, 'UTC'),
    -- retention, or a rule id (r_<n>)
    `reason` String,
    `recorded_at` DateTime64(3, 'UTC') DEFAULT now64(3),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, source_name, item_id)
TTL toDateTime(recorded_at) + INTERVAL 90 DAY
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;
