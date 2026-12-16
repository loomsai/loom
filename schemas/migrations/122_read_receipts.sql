-- Read receipts (docs/architecture/read-receipts.md).
--
-- loom.read_receipts: one row per memory row or document chunk an agent read's answer
-- carried, with the revision the read held, written when LOOM_READ_RECEIPTS_ENABLED is
-- on. It holds identifiers and a hash, never content or query text. A row is filed
-- under the namespace that holds the item, so one read over several namespaces writes
-- under each. Sorted by item: an item's reads are one primary-key range, filtered by
-- revision, and the bloom index serves "what was this run served". A trace that expires
-- after 190 days, so every row is kept at least six calendar months (184 days at
-- most); whole monthly parts drop, so a row can outlive that by the rest of its
-- month. Erased per namespace and per user (user_id or actor).
CREATE TABLE IF NOT EXISTS loom.read_receipts
(
    `ts` DateTime DEFAULT now(),
    `org` LowCardinality(String),
    -- The namespace that holds the item, which is not always the one the read named.
    `namespace` LowCardinality(String),
    -- 'memory' or 'document'.
    `kind` LowCardinality(String),
    -- The memory key, or the document's source URI.
    `item_key` String,
    -- Memory: the row version the read held. Document: its revision. 0: not recorded.
    `version` UInt64 DEFAULT 0,
    -- Memory: the stored content hash of the row the read held. '': not recorded.
    `content_sha256` String DEFAULT '',
    -- Document: the stored version of the revision, which tells apart two writes that
    -- numbered the same revision. 0 for memory.
    `doc_version` UInt64 DEFAULT 0,
    -- Document: the chunk served. -1: the whole item.
    `chunk_idx` Int32 DEFAULT -1,
    -- The op the caller invoked.
    `operation` LowCardinality(String),
    `request_id` String DEFAULT '',
    `run_id` String DEFAULT '-',
    -- The reader: the token's subject and id, and the identity tuple it read as.
    `actor` String DEFAULT '',
    `token_id` String DEFAULT '',
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    INDEX run_id_bloom_idx run_id TYPE bloom_filter(0.01) GRANULARITY 1,
    -- A private mirror's reads are never receipted, and no receipted read serves a code
    -- store's rows.
    CONSTRAINT ordinary_namespaces_only CHECK NOT match(namespace, '^(acl|crs)-[0-9a-f]{24}$')
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(ts)
ORDER BY (org, namespace, kind, item_key, ts)
TTL ts + INTERVAL 190 DAY
SETTINGS non_replicated_deduplication_window = 1000, ttl_only_drop_parts = 1;
