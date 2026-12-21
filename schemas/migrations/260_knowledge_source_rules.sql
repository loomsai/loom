-- A served source's exclusion rules (docs/architecture/source-governance.md): typed values
-- the sync compares before it fetches an item, and the normalized keys it compares. A
-- participant rule holds an email, a Slack id or a speaker name, and a note may say why; a
-- document rule's note holds the document's title: all are served to namespace admins
-- only. The table is deleted by the namespace erasure's knowledge_sources.retire step,
-- never by a user erasure, since a rule that names a person keeps that person's meetings
-- out; a speaker erasure rewrites a document rule's note that names the person. Writes
-- wait for every live replica to run this file (SOURCE_RULES_MIGRATION).
CREATE TABLE IF NOT EXISTS loom.knowledge_source_rules
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_name` LowCardinality(String),
    -- r_<n>, unique for the source name and never reused
    `rule_id` String,
    `source_id` UUID,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    -- title_contains | participant | meeting | occurrence | thread | document
    `kind` LowCardinality(String),
    -- the kind's typed value, a JSON object of strings; '{}' once removed
    `value` String,
    -- normalized keys: t:<text>, email:/slack_id:/name:<id>, m:<id>, o:<id>:<from>:<to>,
    -- c:<channel>:<ts>, a:<address>
    `match_keys` Array(String),
    `note` String DEFAULT '',
    -- active | removed
    `state` LowCardinality(String),
    `created_by` String,
    `created_at` DateTime64(3, 'UTC') DEFAULT now64(3),
    `removed_by` String DEFAULT '',
    `removed_at` Nullable(DateTime64(3, 'UTC')),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, source_name, rule_id)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;
