-- Links between items, address aliases, typed facet values and derivation records
-- (docs/architecture/links.md). Every row is derived from one item, the owner: an item's
-- typed links to other items and entities (loom.item_links, with both ends of each in
-- loom.item_link_ends), the old addresses, lookup forms and external keys that name an
-- item (loom.address_aliases, with the same rows keyed by owner in
-- loom.address_alias_owners), its typed field values (loom.document_facets, keyed by item
-- in loom.document_facet_items), the record of which revision they were derived from
-- (loom.item_derivations), and the audit samples of a source's reference extractors
-- (loom.link_audit_labels). Each row carries the identity tuple of its writer. A version
-- is nanoseconds and a removal is a tombstone row (`removed`); no table has a projection,
-- a TTL or a partition key, so an erasure deletes rows with a lightweight delete.
-- An address key (from_key, to_key, end_key, other_key, alias_key) is the first 8 bytes
-- of sha256(org \0 canonical address), never 0 (server/knowledge/domain/addresses.py).
-- A namespace erasure deletes every table's rows of the namespace. A user erasure deletes
-- every version of each key holding a row the user wrote, a link or alias naming the
-- user's person entity, and a person assertion the user made, whoever owns it. An MV
-- carries no delete, so an erasure deletes both tables of each pair, the one keyed by
-- owner last.
-- A build of this file alone writes no row: link writes wait until every live process
-- runs a later migration of their own, so a build with no writer to retract or alias
-- what it stores never sees a row.
CREATE TABLE IF NOT EXISTS loom.item_links
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    -- the asserting item's stored address; a mirrored item keeps its #<source_id> suffix
    `owner_uri` String,
    -- field:<name> | stated:text | extractor:<source key>/<id>@<v> | block:<source key>/<id>@<v>
    -- | board:<id> | person:<actor> | agent:<actor>
    `asserter` String,
    `relation` LowCardinality(String),
    -- canonical addresses (addresses.canonical); a mirror suffix is never stored here
    `from_address` String,
    `to_address` String,
    -- addresses.key(org, address): first 8 bytes of sha256(org \0 address), never 0
    `from_key` UInt64,
    `to_key` UInt64,
    `basis` Enum8('declared' = 1, 'stated' = 2, 'inferred' = 3, 'decided' = 4),
    `authority` Enum8('strong' = 1, 'lead' = 2),
    -- what decided a strong `authority`: a trust-policy entry id, relation:<name> when the
    -- relation's authority class did, or an explicit declarer's rule; '' for a lead
    `authority_rule` String DEFAULT '',
    -- typed by the relation's attribute schema; values in their canonical text form
    `attributes` Map(LowCardinality(String), String),
    -- the link's own validity (an upstream membership or a release window); 0 = open
    `valid_from` DateTime64(3, 'UTC') DEFAULT toDateTime64(0, 3, 'UTC'),
    `valid_to` DateTime64(3, 'UTC') DEFAULT toDateTime64(0, 3, 'UTC'),
    -- the owner's revision that last wrote this row
    `asserted_revision` UInt64,
    -- when this key was first live; carried from the live row on every rewrite
    `asserted_at` DateTime64(3, 'UTC'),
    `removed` UInt8 DEFAULT 0,
    `removed_at` DateTime64(3, 'UTC') DEFAULT toDateTime64(0, 3, 'UTC'),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String,
    `source_class` LowCardinality(String),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    INDEX user_bloom lowerUTF8(user_id) TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX asserter_bloom asserter TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX from_key_bloom from_key TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX to_key_bloom to_key TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, owner_uri, asserter, relation, to_key, from_key)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;

-- Two rows per link, one per end: every directional read is one keyed read. Only its MV
-- writes it, so `valid_from`, `valid_to`, `removed`, `removed_at` and `version` take no
-- default here.
CREATE TABLE IF NOT EXISTS loom.item_link_ends
(
    `org` LowCardinality(String),
    `end_key` UInt64,
    `relation` LowCardinality(String),
    -- out: this end is the link's from-end; in: its to-end
    `direction` Enum8('out' = 1, 'in' = 2),
    `namespace` LowCardinality(String),
    `owner_uri` String,
    `asserter` String,
    `other_key` UInt64,
    `end_address` String,
    `other_address` String,
    `basis` Enum8('declared' = 1, 'stated' = 2, 'inferred' = 3, 'decided' = 4),
    `authority` Enum8('strong' = 1, 'lead' = 2),
    `authority_rule` String DEFAULT '',
    `attributes` Map(LowCardinality(String), String),
    `valid_from` DateTime64(3, 'UTC'),
    `valid_to` DateTime64(3, 'UTC'),
    `asserted_revision` UInt64,
    `asserted_at` DateTime64(3, 'UTC'),
    `removed` UInt8,
    `removed_at` DateTime64(3, 'UTC'),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String,
    `source_class` LowCardinality(String),
    `version` UInt64,
    INDEX user_bloom lowerUTF8(user_id) TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX owner_bloom owner_uri TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX other_key_bloom other_key TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, end_key, relation, direction, other_key, namespace, owner_uri, asserter)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;

CREATE MATERIALIZED VIEW IF NOT EXISTS loom.item_link_ends_mv TO loom.item_link_ends AS
SELECT org, e.1 AS end_key, relation,
       CAST(e.2, 'Enum8(\'out\' = 1, \'in\' = 2)') AS direction,
       namespace, owner_uri, asserter, e.3 AS other_key, e.4 AS end_address, e.5 AS other_address,
       basis, authority, authority_rule, attributes, valid_from, valid_to, asserted_revision,
       asserted_at, removed, removed_at, agent, user_id, session_id, actor, source_class, version
FROM loom.item_links
ARRAY JOIN [(from_key, 'out', to_key, from_address, to_address),
            (to_key, 'in', from_key, to_address, from_address)] AS e;

-- Old addresses, lookup forms and external keys of an item, keyed by the alias's address.
CREATE TABLE IF NOT EXISTS loom.address_aliases
(
    `org` LowCardinality(String),
    `alias_key` UInt64,
    -- the namespace of the writer that knows the mapping; read only by callers who read it
    `namespace` LowCardinality(String),
    `canonical_address` String,
    -- the item whose write asserted the alias ('' for a source-level mapping)
    `owner_uri` String,
    `alias_address` String,
    `reason` Enum8('moved' = 1, 'lookup_form' = 2, 'external_key' = 3),
    `source_name` LowCardinality(String) DEFAULT '',
    `asserted_revision` UInt64 DEFAULT 0,
    `asserted_at` DateTime64(3, 'UTC'),
    `removed` UInt8 DEFAULT 0,
    `removed_at` DateTime64(3, 'UTC') DEFAULT toDateTime64(0, 3, 'UTC'),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String,
    `source_class` LowCardinality(String),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    INDEX user_bloom lowerUTF8(user_id) TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX owner_bloom owner_uri TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, alias_key, namespace, canonical_address, owner_uri)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;

-- The same rows keyed by their owner. Only its MV writes it.
CREATE TABLE IF NOT EXISTS loom.address_alias_owners
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `owner_uri` String,
    `alias_key` UInt64,
    `canonical_address` String,
    `alias_address` String,
    `reason` Enum8('moved' = 1, 'lookup_form' = 2, 'external_key' = 3),
    `source_name` LowCardinality(String),
    `asserted_revision` UInt64,
    `asserted_at` DateTime64(3, 'UTC'),
    `removed` UInt8,
    `removed_at` DateTime64(3, 'UTC'),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String,
    `source_class` LowCardinality(String),
    `version` UInt64,
    INDEX user_bloom lowerUTF8(user_id) TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, owner_uri, alias_key, canonical_address)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;

CREATE MATERIALIZED VIEW IF NOT EXISTS loom.address_alias_owners_mv TO loom.address_alias_owners AS
SELECT org, namespace, owner_uri, alias_key, canonical_address, alias_address, reason, source_name,
       asserted_revision, asserted_at, removed, removed_at, agent, user_id, session_id, actor,
       source_class, version
FROM loom.address_aliases;

-- One row per (item, field, value): a filter is a key range, a count a scan of one field.
CREATE TABLE IF NOT EXISTS loom.document_facets
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `field` LowCardinality(String),
    -- canonical text of the typed value: keyword/enum as given, number and duration in
    -- shortest decimal form, datetime ISO UTC, version as written, boolean 'true'/'false',
    -- person and address as canonical addresses
    `value` String,
    `source_uri` String,
    `value_type` Enum8('keyword' = 1, 'enum' = 2, 'number' = 3, 'version' = 4, 'datetime' = 5,
                       'duration' = 6, 'boolean' = 7, 'person' = 8, 'address' = 9),
    -- number; duration in seconds; boolean 0/1
    `value_number` Float64 DEFAULT 0,
    `value_time` DateTime64(3, 'UTC') DEFAULT toDateTime64(0, 3, 'UTC'),
    -- version components, compared as an array so 26.10 sorts after 26.9
    `value_version` Array(UInt32) DEFAULT [],
    `source_name` LowCardinality(String) DEFAULT '',
    -- the profile rule that produced the value, and the item revision
    `rule_id` String,
    `revision` UInt64,
    -- explain: {"span": [start, end], "author": "...", "block": "<id>@<v>"}; no item text
    `explain` String DEFAULT '{}',
    `removed` UInt8 DEFAULT 0,
    `removed_at` DateTime64(3, 'UTC') DEFAULT toDateTime64(0, 3, 'UTC'),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String,
    `source_class` LowCardinality(String),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    INDEX user_bloom lowerUTF8(user_id) TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX uri_bloom source_uri TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX person_value value TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, field, value, source_uri)
SETTINGS index_granularity = 8192, non_replicated_deduplication_window = 1000;

-- The same rows keyed by item. Only its MV writes it.
CREATE TABLE IF NOT EXISTS loom.document_facet_items
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_uri` String,
    `field` LowCardinality(String),
    `value` String,
    `value_type` Enum8('keyword' = 1, 'enum' = 2, 'number' = 3, 'version' = 4, 'datetime' = 5,
                       'duration' = 6, 'boolean' = 7, 'person' = 8, 'address' = 9),
    `value_number` Float64 DEFAULT 0,
    `value_time` DateTime64(3, 'UTC') DEFAULT toDateTime64(0, 3, 'UTC'),
    `value_version` Array(UInt32) DEFAULT [],
    `source_name` LowCardinality(String) DEFAULT '',
    `rule_id` String,
    `revision` UInt64,
    `explain` String DEFAULT '{}',
    `removed` UInt8 DEFAULT 0,
    `removed_at` DateTime64(3, 'UTC') DEFAULT toDateTime64(0, 3, 'UTC'),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String,
    `source_class` LowCardinality(String),
    `version` UInt64,
    INDEX user_bloom lowerUTF8(user_id) TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX person_value value TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, source_uri, field, value)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;

CREATE MATERIALIZED VIEW IF NOT EXISTS loom.document_facet_items_mv TO loom.document_facet_items AS
SELECT org, namespace, source_uri, field, value, value_type, value_number, value_time, value_version,
       source_name, rule_id, revision, explain, removed, removed_at, agent, user_id, session_id,
       actor, source_class, version
FROM loom.document_facets;

-- What an item's links, aliases and facets were derived from: its revision, content hash
-- and profile, and the counts of the derivation. Holds no item text.
CREATE TABLE IF NOT EXISTS loom.item_derivations
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_uri` String,
    `source_name` LowCardinality(String) DEFAULT '',
    `revision` UInt64,
    `content_sha256` String,
    -- the profile version, and the class digests it was derived under; 0 / '' = none
    `profile_version` UInt32 DEFAULT 0,
    `profile_digest` String DEFAULT '',
    -- pending: written before a derivation's link rows; current: after every one of them
    `state` Enum8('current' = 1, 'retracted' = 2, 'pending' = 3),
    `links_written` UInt32 DEFAULT 0,
    `links_retracted` UInt32 DEFAULT 0,
    `links_invalid` UInt32 DEFAULT 0,
    `links_refused` UInt32 DEFAULT 0,
    `links_capped` UInt32 DEFAULT 0,
    `matches_dropped` UInt32 DEFAULT 0,
    `facets_written` UInt32 DEFAULT 0,
    `facets_dropped` UInt32 DEFAULT 0,
    -- reason -> count for the item's last derivation
    `counts` Map(LowCardinality(String), UInt32),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String,
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    INDEX user_bloom lowerUTF8(user_id) TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX state_set state TYPE set(3) GRANULARITY 1
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, source_uri)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;

-- Audit samples of a source's reference extractors and their labels, keyed by the
-- extractor version a precision bound is computed over.
CREATE TABLE IF NOT EXISTS loom.link_audit_labels
(
    `org` LowCardinality(String),
    -- the namespace of the source whose profile holds the extractor
    `namespace` LowCardinality(String),
    `source_name` LowCardinality(String),
    `extractor_id` String,
    `extractor_version` UInt32,
    -- hex cityHash64 of (owner namespace, owner_uri, asserter, relation, to_key, from_key)
    `sample_id` String,
    `owner_namespace` LowCardinality(String),
    `owner_uri` String,
    `owner_revision` UInt64,
    `relation` LowCardinality(String),
    `from_address` String,
    `to_address` String,
    -- the match's span in the owner's stored text at owner_revision; the text is read at view time
    `span_start` UInt32,
    `span_end` UInt32,
    `label` Enum8('unlabelled' = 0, 'correct' = 1, 'incorrect' = 2),
    `labelled_at` DateTime64(3, 'UTC') DEFAULT toDateTime64(0, 3, 'UTC'),
    `removed` UInt8 DEFAULT 0,
    `agent` LowCardinality(String) DEFAULT '-',
    -- the labelling admin's principal ('-' while unlabelled)
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String,
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    INDEX user_bloom lowerUTF8(user_id) TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, source_name, extractor_id, extractor_version, sample_id)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;
