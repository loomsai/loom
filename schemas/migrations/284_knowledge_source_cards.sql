-- loom.knowledge_source_cards: an admin's description and tags of a document source or a
-- repository document set, and its item descriptions and tags by item key
-- (docs/features/knowledge.md, Source cards). Beside the registry, not in it: a card is
-- edited without rewriting the sealed registration, and a later column survives an older
-- build's write (rmt_carry). Written only once every live replica runs this migration
-- (catalog_admin.require_cards_fleet), so every build that runs an erasure knows it.
-- Admin text, no memory content.
CREATE TABLE IF NOT EXISTS loom.knowledge_source_cards
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    -- A source name, or 'repo:<repository>' for a repository document set; a source name
    -- holds no colon, so the two never collide.
    `card_key` String,
    -- The source id the row was written for ('' for a repository set), in the key: a source
    -- re-added under the same name starts with a card of its own, into which no older
    -- build's write carries a column of the earlier source's card.
    `source_id` String DEFAULT '',
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',
    `source_class` LowCardinality(String) DEFAULT 'asserted',
    `description` String DEFAULT '',
    `tags` Array(String) DEFAULT [],
    `item_descriptions` Map(String, String),
    `item_tags` Map(String, Array(String)),
    -- The admin's grade of how far readers may rely on the source: primary, authoritative,
    -- corroborating or unrated.
    `authority` LowCardinality(String) DEFAULT 'unrated',
    `updated_by` String DEFAULT '',
    `updated_at` DateTime64(3, 'UTC') DEFAULT now64(3),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, card_key, source_id)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;
