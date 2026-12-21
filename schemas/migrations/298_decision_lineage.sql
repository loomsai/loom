-- The decision lineage shape (docs/architecture/decision-lineage.md, Versions and their
-- sources). Each lineage edge gains the time its source said the decision, the speaker of
-- its outcome quote as the source holds it with the speaker's person keys (keyed hashes,
-- never an address), the record versions it supports, its scope and its stance ('' on an
-- edge an earlier build wrote, which supports the active version). The erasure stamp
-- empties the speaker columns with the quotes. Additive with defaults, so an older build's
-- insert writes defaults and its read ignores them.
ALTER TABLE loom.decision_sources
    ADD COLUMN IF NOT EXISTS `said_at` Nullable(DateTime64(3, 'UTC')),
    ADD COLUMN IF NOT EXISTS `speaker` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `speaker_keys` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `record_ids` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `scope` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `stance` LowCardinality(String) DEFAULT '';

-- loom.decision_proposals: a version of a decision a source stated that waits for a
-- reviewer instead of becoming current. `base_record_id` is the current version it would
-- supersede; `record_json` is the proposed record; `doc_user_id` is the quoted document's
-- writer, so a user erasure finds the row after the document itself is gone. A key holds at
-- most one pending proposal. Mined text: erased with its decision's namespace, its quoted
-- document's namespace and writer, and its decision key's purge.
CREATE TABLE IF NOT EXISTS loom.decision_proposals
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `memory_key` String,
    `proposal_id` String,
    `base_record_id` String DEFAULT '',
    `record_json` String DEFAULT '{}',
    `said_at` DateTime64(3, 'UTC'),
    `doc_namespace` String,
    `source_uri` String,
    `doc_user_id` String DEFAULT '',
    `quotes` String DEFAULT '[]',
    -- pending, accepted, declined, superseded or deleted.
    `state` LowCardinality(String),
    `decided_by` String DEFAULT '',
    `decided_at` Nullable(DateTime64(3, 'UTC')),
    `created_at` DateTime64(3, 'UTC') DEFAULT now64(3),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    INDEX source_uri_bloom source_uri TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, agent, user_id, session_id, memory_key, proposal_id)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;
