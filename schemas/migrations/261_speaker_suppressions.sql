-- The hashed identifiers of a person a speaker erasure erased, per namespace
-- (docs/architecture/speaker-erasure.md): every later discussion write of the namespace
-- drops that person's turns. No clear identifier: each column holds
-- `person_hash(org, kind, value)` or a document's `address_sha256`. Deleted by a namespace
-- erasure's speaker_suppressions.delete step and with the org, never by a TTL. Written
-- only once every live replica runs this file (SPEAKER_ERASURE_MIGRATION).
CREATE TABLE IF NOT EXISTS loom.speaker_suppressions
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    -- 'sx_' and 12 hex of sha256(erasure_id ':' namespace)
    `entry_id` String,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `erasure_id` UUID,
    `reference` String DEFAULT '',
    `email_sha256` Array(String),
    `slack_id_sha256` Array(String),
    `name_sha256` Array(String),
    `title_token_sha256` Array(String),
    -- address_sha256 of the documents the erasure retitled: a re-sync keeps them neutral
    `retitled_sha256` Array(String) DEFAULT [],
    -- address_sha256 -> name hashes of the documents the admin narrowed ([] deselects)
    `selected` Map(String, Array(String)) DEFAULT map(),
    -- address_sha256 of the titles the admin kept: never retitled
    `kept_titles` Array(String) DEFAULT [],
    -- namespaces whose decisions the erasure purges; ['*'] for an org admin's erasure
    `decision_reach` Array(String) DEFAULT [],
    -- decisions that name the person without quoting them go too
    `include_naming_decisions` UInt8 DEFAULT 0,
    `retitle_later` UInt8 DEFAULT 0,
    -- {"emails": n, "slack_user_ids": n, "speaker_names": n}
    `counts` String DEFAULT '{}',
    -- active | removed
    `state` LowCardinality(String),
    `created_at` DateTime64(3, 'UTC') DEFAULT now64(3),
    `removed_by` String DEFAULT '',
    `removed_at` Nullable(DateTime64(3, 'UTC')),
    `version` UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, entry_id)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;

-- A saga's ticket reference (any scope) and a speaker saga's timestamps and counts.
-- Written non-empty only once every live replica runs this file: a recovery rewrite of
-- the row by a build before it would drop both (docs/architecture/rolling-upgrades.md).
ALTER TABLE loom.erasure_requests ADD COLUMN IF NOT EXISTS `reference` String DEFAULT '';
ALTER TABLE loom.erasure_requests ADD COLUMN IF NOT EXISTS `detail` String DEFAULT '';

-- A speaker wait row's decisions, each the JSON [namespace, agent, user_id, session_id,
-- memory_key], written before the purge they guard: a purge left unconfirmed has deleted
-- their heads, so the release purges them again by key. Only a build that runs this file
-- writes a speaker row; every other row keeps the default.
ALTER TABLE loom.erasure_hold_waits ADD COLUMN IF NOT EXISTS `decision_keys` Array(String) DEFAULT [];

-- A speaker saga's write-ahead lists, one row per item, each written once before the
-- write it guards: addresses, revisions read, decision keys and hash prefixes, no text.
-- Postgres holds a copy (pg_migrations/073_speaker_erasure_items.sql), so a replay after
-- a restore of either store finds the lists in the other.
CREATE TABLE IF NOT EXISTS loom.speaker_erasure_items
(
    `org` LowCardinality(String),
    `erasure_id` UUID,
    -- document | deleted | held | decision | title_kept
    `kind` LowCardinality(String),
    -- the document's namespace; for a decision, its key's
    `namespace` LowCardinality(String),
    -- the address; for a decision, the JSON [namespace, agent, user_id, session_id, memory_key]
    `key` String,
    -- document: {"rev", "turns", "participants", "retitled", "new", "removed"};
    -- deleted: {"doc_id", "rev", "turns", "new"}; '' otherwise
    `value` String DEFAULT '',
    -- the saga's, for the TTL
    `requested_at` DateTime,
    `version` UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, erasure_id, kind, namespace, key)
TTL requested_at + toIntervalDay(90)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;
