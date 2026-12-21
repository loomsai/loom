-- loom.knowledge_source_stats: what the catalogue shows of a source that a refresh computes
-- (docs/features/knowledge.md, Catalogue): per item and access list the copies counted
-- (`count`), the items and their states (`item`) and the four clocks (`clocks`). Derived
-- and rebuilt by the governance pass's catalogue leg, or for a mirrored source at the end of
-- its sync turn; a row derived from mirrored copies lives under the mirror, so nothing of a
-- mirror leaves it. Each refresh writes one generation (`computed_at`); older generations
-- stay for 7 days, since a source's newest clocks row names the item and count
-- generations that stand, each for up to six days. Written only once every live replica
-- runs this migration (catalog_stats.require_stats_fleet), so every build that erases a
-- namespace deletes its rows. Item names and copied access lists, no memory content.
CREATE TABLE IF NOT EXISTS loom.knowledge_source_stats
(
    `org` LowCardinality(String),
    -- The namespace whose copies the row describes: the source's home namespace, or for a
    -- mirrored source its mirror.
    `namespace` LowCardinality(String),
    `source_id` String,
    `home_namespace` LowCardinality(String),
    `source_name` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    -- item | count | clocks
    `kind` LowCardinality(String),
    `computed_at` DateTime64(3, 'UTC'),
    `item_key` String DEFAULT '',
    -- sha256 of access_json for a mirrored source's count row; '' for a namespace-wide one.
    `access_digest` String DEFAULT '',
    `access_json` String DEFAULT '',
    `item_name` String DEFAULT '',
    `item_private` Bool DEFAULT false,
    `follow_state` LowCardinality(String) DEFAULT '',
    -- confirmed | pending_notice
    `confirmation` LowCardinality(String) DEFAULT '',
    `pending_since` Nullable(DateTime64(3, 'UTC')),
    -- fresh | stale | unknown
    `listing_state` LowCardinality(String) DEFAULT '',
    -- current | behind | not_applicable
    `content_state` LowCardinality(String) DEFAULT '',
    `content_at` Nullable(DateTime64(3, 'UTC')),
    `documents` UInt64 DEFAULT 0,
    `oldest_at` Nullable(DateTime64(3, 'UTC')),
    `newest_at` Nullable(DateTime64(3, 'UTC')),
    -- The clocks JSON of a clocks row; '{}' for an item or count row.
    `body` String DEFAULT '{}',
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, source_id, kind, computed_at, item_key, access_digest)
TTL toDateTime(computed_at) + toIntervalDay(7)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;
