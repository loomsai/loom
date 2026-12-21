-- Who a read served, what it read through, and a private store for reads that touched a
-- mirror, ran as private work or served a reserved name
-- (docs/architecture/read-receipts.md).
--
-- New columns on loom.read_receipts:
-- `receipt_id`: the record's identity. A row a build writes carries a random UUID; a row
-- stored before this file, or written by the build before it, takes the default, a hash
-- of its own columns, so it reads as the same id every time (a random default would be
-- computed again at each read of a part written before the column existed).
-- `bot`: the bot principal behind the read, '' for none.
-- `person`: the person the read was made for, such as `unmapped:<id>` for an upstream user
-- with no Loom account that a trusted caller named; '' for none.
-- `audience`: the principals the answer reached (`user:<p>`, `group:<g>`, ...).
-- `source_id`, `leg`, `credential_mode`: the source an item came from, whether it was read
-- from the index or live, and the credential a live read used ('' on an indexed leg).
-- `op_digest`, `rows`, `bytes`: a live operation's digest of its operation id and
-- parameters, and the size of its result. A digest, never a value.
--
-- Every person, user and erasure term compares the lower-cased value
-- (`lowerUTF8(col) IN {sp:Array(String)}`), so those indexes are on that expression: an
-- index on the bare column serves no such term. No index is materialized (that would be a
-- mutation): parts written before this file are read in full until retention drops them.
ALTER TABLE loom.read_receipts
    ADD COLUMN IF NOT EXISTS `receipt_id` UUID DEFAULT reinterpretAsUUID(sipHash128(org, namespace,
        kind, item_key, toUnixTimestamp(ts), request_id, actor, token_id, version, chunk_idx,
        operation)),
    ADD COLUMN IF NOT EXISTS `bot` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `person` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `audience` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `source_id` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `leg` LowCardinality(String) DEFAULT 'indexed',
    ADD COLUMN IF NOT EXISTS `credential_mode` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `op_digest` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `rows` UInt64 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `bytes` UInt64 DEFAULT 0,
    ADD INDEX IF NOT EXISTS person_lc_bloom_idx lowerUTF8(person) TYPE bloom_filter(0.01) GRANULARITY 1,
    ADD INDEX IF NOT EXISTS actor_lc_bloom_idx lowerUTF8(actor) TYPE bloom_filter(0.01) GRANULARITY 1,
    ADD INDEX IF NOT EXISTS user_id_lc_bloom_idx lowerUTF8(user_id) TYPE bloom_filter(0.01) GRANULARITY 1,
    ADD INDEX IF NOT EXISTS audience_lc_bloom_idx arrayMap(a -> lowerUTF8(a), audience)
        TYPE bloom_filter(0.01) GRANULARITY 1,
    ADD INDEX IF NOT EXISTS bot_bloom_idx bot TYPE bloom_filter(0.01) GRANULARITY 1,
    ADD INDEX IF NOT EXISTS source_id_bloom_idx source_id TYPE bloom_filter(0.01) GRANULARITY 1;

-- loom.read_receipts_private: the receipts of every answer that read a mirror, ran as
-- private work or served an item under a reserved name, whatever namespace each item is
-- in, so it takes no namespace constraint. The same columns and defaults as
-- loom.read_receipts; sorted by time within a namespace, since it is read by window and
-- by request or item through the bloom indexes. No projection on either table: both are
-- lightweight-deleted. No TTL: the retention pass applies `retention_read_receipts_days`
-- to both (server/storage/retention_overrides.py), dropping whole monthly parts; the next
-- file removes the ordinary table's own.
CREATE TABLE IF NOT EXISTS loom.read_receipts_private
(
    `ts` DateTime DEFAULT now(),
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `kind` LowCardinality(String),
    `item_key` String,
    `version` UInt64 DEFAULT 0,
    `content_sha256` String DEFAULT '',
    `doc_version` UInt64 DEFAULT 0,
    `chunk_idx` Int32 DEFAULT -1,
    `operation` LowCardinality(String),
    `request_id` String DEFAULT '',
    `run_id` String DEFAULT '-',
    `actor` String DEFAULT '',
    `token_id` String DEFAULT '',
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `consumer` LowCardinality(String) DEFAULT '',
    `as_of_ns` UInt64 DEFAULT 0,
    `receipt_id` UUID DEFAULT reinterpretAsUUID(sipHash128(org, namespace, kind, item_key,
        toUnixTimestamp(ts), request_id, actor, token_id, version, chunk_idx, operation)),
    `bot` LowCardinality(String) DEFAULT '',
    `person` String DEFAULT '',
    `audience` Array(String) DEFAULT [],
    `source_id` String DEFAULT '',
    `leg` LowCardinality(String) DEFAULT 'indexed',
    `credential_mode` LowCardinality(String) DEFAULT '',
    `op_digest` String DEFAULT '',
    `rows` UInt64 DEFAULT 0,
    `bytes` UInt64 DEFAULT 0,
    INDEX run_id_bloom_idx run_id TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX request_id_bloom_idx request_id TYPE bloom_filter(0.01) GRANULARITY 1,
    -- The key places item_key after ts, so an item lookup needs its own index.
    INDEX item_key_bloom_idx item_key TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX person_lc_bloom_idx lowerUTF8(person) TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX actor_lc_bloom_idx lowerUTF8(actor) TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX user_id_lc_bloom_idx lowerUTF8(user_id) TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX audience_lc_bloom_idx arrayMap(a -> lowerUTF8(a), audience) TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX bot_bloom_idx bot TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX source_id_bloom_idx source_id TYPE bloom_filter(0.01) GRANULARITY 1
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(ts)
ORDER BY (org, namespace, ts, item_key)
SETTINGS non_replicated_deduplication_window = 1000, ttl_only_drop_parts = 1, index_granularity = 8192;
