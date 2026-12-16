-- Regression suites (docs/architecture/regression-suites.md, `knowledge.suites.publish`).
--
-- loom.knowledge_suites: one row per published revision of a namespace's suite, numbered
-- from 1; the highest revision is the suite. A suite names the memory keys and key
-- prefixes it covers and holds the cases a change to those keys must not break. A row is
-- only inserted, under a claim on the namespace's suites, so one revision is one row.
-- `cases` is the only column with case text; `case_ids` and `case_kinds` repeat its ids
-- and kinds so a listing reads no text. The table is small and read by key prefix, so
-- its granule is 64 rows: a self-hosted server refuses to change that on a table that
-- holds parts. Rows leave with their namespace's erasure. A build that predates this
-- table never reads it.
CREATE TABLE IF NOT EXISTS loom.knowledge_suites
(
    `org` LowCardinality(String),
    `namespace` String,
    `suite` String,
    `revision` UInt32,
    -- What the suite covers: exact memory keys, and prefixes of keys. Both empty: the
    -- suite is retired and covers nothing.
    `memory_keys` Array(String),
    `memory_key_prefixes` Array(String),
    -- The id and kind ('expect', 'decline', 'must_not_state') of each case, in one order.
    `case_ids` Array(String),
    `case_kinds` Array(LowCardinality(String)),
    -- The cases as canonical JSON: sorted by id, sorted keys, compact.
    `cases` String,
    -- The actor that published the revision.
    `written_by` String,
    `written_at` DateTime64(3, 'UTC')
)
ENGINE = MergeTree
ORDER BY (org, namespace, suite, revision)
SETTINGS index_granularity = 64, non_replicated_deduplication_window = 1000;
