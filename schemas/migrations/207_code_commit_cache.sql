-- The second level of the code plane's per-commit cache (server/code/app/commit_cache.py):
-- one payload per (org, namespace, key). The key holds the payload's kind, its version and
-- a digest of its arguments, and `commit` is the indexed commit the payload answers, so an
-- entry stays correct for its key and the TTL only bounds space. Index-derived text, no
-- memory or session content; purged with the namespace (`code_index.purge`).
CREATE TABLE IF NOT EXISTS loom.code_commit_cache
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `key` String,
    `commit` FixedString(40),
    `kind` LowCardinality(String),
    `payload` String CODEC(ZSTD(3)),
    `created_at` DateTime DEFAULT now()
)
ENGINE = ReplacingMergeTree(created_at)
PARTITION BY toYYYYMMDD(created_at)
ORDER BY (org, namespace, key)
TTL created_at + toIntervalDay(7)
SETTINGS index_granularity = 1024, ttl_only_drop_parts = 1, non_replicated_deduplication_window = 1000;
