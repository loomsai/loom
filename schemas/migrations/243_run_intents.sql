-- What each run is changing: the paths and symbols it edited or declared, and, for each symbol
-- it changes, the files that call it (kind radius, keyed by the calling file's path). One row
-- per (run, path, symbol, source, kind) and principal that reported it; repeated reports
-- merge: first_seen keeps the earliest, last_seen the latest. `actor` is in the key so two
-- principals' reports of one key never merge: a user erasure by actor finds every row, and
-- every summary, the person wrote. Advisory coordination state: expires 30 days after
-- last_seen, whole days at a time. Older builds neither read nor write it. The key leads with
-- repo_id, not namespace: every overlap read asks for the rows on some paths of a repository,
-- across namespaces, and the reader's tier is applied after the read
-- (docs/architecture/run-coordination.md).
CREATE TABLE IF NOT EXISTS loom.run_intents
(
    `org` LowCardinality(String),
    `repo_id` String,
    `path` String,
    `symbol` String DEFAULT '',
    `namespace` LowCardinality(String),
    `run_id` String,
    `source` LowCardinality(String),
    `kind` LowCardinality(String),
    `agent` SimpleAggregateFunction(any, String),
    `user_id` SimpleAggregateFunction(any, String),
    `session_id` SimpleAggregateFunction(any, String),
    `actor` String,
    `source_class` SimpleAggregateFunction(any, String),
    `branch` SimpleAggregateFunction(anyLast, String),
    `summary` SimpleAggregateFunction(anyLast, String),
    `subagent` SimpleAggregateFunction(anyLast, String),
    `first_seen` SimpleAggregateFunction(min, DateTime64(3)) DEFAULT now64(3),
    `last_seen` SimpleAggregateFunction(max, DateTime64(3)) DEFAULT now64(3),
    INDEX run_id_bloom_idx run_id TYPE bloom_filter(0.01) GRANULARITY 1
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMMDD(last_seen)
ORDER BY (org, repo_id, path, symbol, namespace, run_id, source, kind, actor)
TTL toDateTime(last_seen) + toIntervalDay(30)
SETTINGS index_granularity = 8192, non_replicated_deduplication_window = 1000, ttl_only_drop_parts = 1;
