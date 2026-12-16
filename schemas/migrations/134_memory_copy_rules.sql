-- A copy rule belongs to the namespace it writes into: a source namespace of the same
-- org, typed conditions as JSON, the subject that owns it and whether it is enabled
-- (docs/architecture/copy-rules.md). A row holds names, predicates and a principal,
-- never a memory value. An older build has no op for the table and no erasure step,
-- so `memory.copy_rule.set` stores nothing until every live replica runs this file.
CREATE TABLE IF NOT EXISTS loom.memory_copy_rules
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `rule_id` String,
    `revision` UInt32,
    `owner` String,
    `enabled` Bool DEFAULT false,
    `from_namespace` LowCardinality(String),
    `conditions` String,
    `created_at` DateTime64(3),
    `updated_at` DateTime64(3),
    `tombstoned_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `version` UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, rule_id)
SETTINGS non_replicated_deduplication_window = 1000;
