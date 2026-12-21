-- Held credential-shaped values of documents: one row per (document, detected value). The
-- value itself is sealed (purpose knowledge.held_span); the stored text holds a placeholder
-- where it was, so no stored text, chunk or preview holds it
-- (docs/features/knowledge.md#secret-screening). match_hmac is an HMAC of the value under
-- the deployment's hold key, so neither it nor item_id is a dictionary oracle for a short
-- secret. placeholder_ref is the reference the value's placeholder carries, a hash of its
-- key and its document, so no placeholder links two documents' values. `state` records a
-- decision on the value (released or purged), which the next write of the same value
-- follows.
CREATE TABLE IF NOT EXISTS loom.knowledge_held_items
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_uri` String,
    `match_hmac` String,
    `item_id` String,
    `placeholder_ref` String,
    `kind` LowCardinality(String),
    `source_name` String DEFAULT '',
    `revision` UInt64 DEFAULT 0,
    `chunk_idx` UInt32 DEFAULT 0,
    `char_starts` Array(UInt32) DEFAULT [],
    `preview` String DEFAULT '',
    `sealed_span` String DEFAULT '',
    `state` LowCardinality(String) DEFAULT 'held',
    `held_at` DateTime64(3) DEFAULT now64(3),
    `decided_by` String DEFAULT '',
    `decided_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',
    `source_class` LowCardinality(String) DEFAULT '',
    `removed` UInt8 DEFAULT 0,
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, source_uri, match_hmac)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;

-- The deployment's hold key: 32 random bytes, sealed (purpose knowledge.hold_key), drawn
-- once under a lease by the first write that holds a value. A sealing-root rotation
-- reseals the row and never changes the key, so every stored match_hmac stays valid.
CREATE TABLE IF NOT EXISTS loom.knowledge_hold_key
(
    `id` UInt8 DEFAULT 0,
    `sealed` String,
    `version` UInt64,
    `created_at` DateTime DEFAULT now()
)
ENGINE = ReplacingMergeTree(version)
ORDER BY id
SETTINGS non_replicated_deduplication_window = 1000;

-- A source's secret policy and allow patterns; '' and [] mean the deployment default and
-- none. Written only once every live replica runs this migration
-- (source_controls.SCREEN_MIGRATION), so an older build's controls write drops neither.
ALTER TABLE loom.knowledge_source_controls
    ADD COLUMN IF NOT EXISTS `secret_policy` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `secret_allow_patterns` Array(String) DEFAULT [];
