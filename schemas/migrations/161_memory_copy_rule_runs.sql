-- The newest unattended run of a copy rule, one row a rule, inserted when the run
-- ends (docs/architecture/copy-rules.md#run-record). A row holds destination-side
-- facts: the revision that ran, what triggered it, its times, an outcome and a reason
-- code, and three counts over the destination. It holds no memory value, key or id, no
-- principal and no count over the source. `from_namespace` is there for the erasure
-- of a source namespace. An older build has no erasure step for the table, so no row
-- is written until every live replica runs this file.
CREATE TABLE IF NOT EXISTS loom.memory_copy_rule_runs
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `rule_id` String,
    `from_namespace` LowCardinality(String),
    `revision` UInt32,
    `trigger` LowCardinality(String),
    `started_at` DateTime64(3),
    `finished_at` DateTime64(3),
    `outcome` LowCardinality(String),
    `reason` LowCardinality(String) DEFAULT '',
    `applied` UInt32 DEFAULT 0,
    `failed` UInt32 DEFAULT 0,
    `pending` UInt32 DEFAULT 0,
    `version` UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, rule_id)
SETTINGS non_replicated_deduplication_window = 1000;
