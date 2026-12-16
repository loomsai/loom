-- Finding counts: how many findings the curator's scheduled pass counted in a namespace,
-- one row per (org, namespace, UTC day) (docs/architecture/curator.md).
--
-- A pass runs the namespace's usage report, its integrity report and its worklist and
-- stores each rule's count under '<source>.<code>'. `version` is the second the pass
-- started, so the newest pass of a day is the day's row, read with FINAL.
--
-- The table holds no memory content: rule codes and kind names the server defines,
-- counts, severities and rule versions; no key, value, user, agent or sample. Its rows
-- leave by TTL, 400 days after their day, a whole part at a time; no erasure removes
-- them.
--
-- A build without the table never reads or writes it. The pass writes it only once every
-- live replica runs this migration.

CREATE TABLE IF NOT EXISTS loom.namespace_finding_counts
(
    org           LowCardinality(String),
    namespace     LowCardinality(String),
    day           Date,                    -- the UTC date the pass started
    computed_at   DateTime64(3, 'UTC'),    -- when the pass started its reports
    -- '<source>.<code>' to its count; source is audit, validate or worklist. Every code
    -- whose rule ran, zero included.
    counts        Map(LowCardinality(String), UInt64),
    severity      Map(LowCardinality(String), LowCardinality(String)),  -- audit and validate keys
    rule_versions Map(LowCardinality(String), UInt32),
    rules_run     Array(LowCardinality(String)),
    -- A rule that did not run, or the bare source name of a report that did not answer.
    rules_skipped Array(LowCardinality(String)),
    complete      UInt8,                   -- 1 when no rule was skipped
    version       UInt64                   -- the epoch second the pass started
)
ENGINE = ReplacingMergeTree(version)
PARTITION BY toYYYYMM(day)
ORDER BY (org, namespace, day)
TTL day + INTERVAL 400 DAY
SETTINGS non_replicated_deduplication_window = 1000, ttl_only_drop_parts = 1;
