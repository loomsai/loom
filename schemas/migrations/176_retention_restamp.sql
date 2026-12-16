-- The restamp of rows written before a retention change: the ledger records, per
-- (org, namespace, table), the change the last finished restamp applied and the one in
-- flight (docs/architecture/clickhouse.md, "Retention stamps").
ALTER TABLE loom.retention_restamps
    ADD COLUMN IF NOT EXISTS done_changed_at DateTime64(3) DEFAULT 0,
    ADD COLUMN IF NOT EXISTS issued_changed_at DateTime64(3) DEFAULT 0,
    ADD COLUMN IF NOT EXISTS issued_tag String DEFAULT '',
    ADD COLUMN IF NOT EXISTS issued_at DateTime64(3) DEFAULT 0;

-- When a change last lengthened what the rows of a namespace, or of an org's namespaces
-- without their own value, keep: the TTL clauses hold those rows at the new value until
-- their restamp.
ALTER TABLE loom.namespaces
    ADD COLUMN IF NOT EXISTS retention_lengthened_at DateTime64(3) DEFAULT 0;
ALTER TABLE loom.org_retention
    ADD COLUMN IF NOT EXISTS retention_lengthened_at DateTime64(3) DEFAULT 0;

-- Per (table, stamp): the backfill that sets every row's stamp from the directory before
-- the table's TTL reads it. `next_org` and `next_namespace` are where it resumes; the
-- range statement in flight carries `issued_tag` and ends at `issued_hi_org`,
-- `issued_hi_namespace` (an empty org: the end of the key space).
CREATE TABLE IF NOT EXISTS loom.retention_backfills
(
    table_name String,
    stamp LowCardinality(String),
    started_at DateTime64(3),
    finished_at DateTime64(3),
    next_org String,
    next_namespace String,
    issued_tag String,
    issued_at DateTime64(3),
    issued_hi_org String,
    issued_hi_namespace String,
    updated_at DateTime64(3)
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (table_name, stamp)
SETTINGS non_replicated_deduplication_window = 1000;

-- Per table: the default its installed TTL carries and the recalculation that follows a
-- lowered one, when its last restamp runs started, and the patch fold in flight.
CREATE TABLE IF NOT EXISTS loom.retention_tables
(
    table_name String,
    default_days UInt16,
    default_lowered_at DateTime64(3),
    recalc_lowered_at DateTime64(3),
    recalc_issued_lowered_at DateTime64(3),
    recalc_issued_at DateTime64(3),
    daily_at DateTime64(3),
    hold_at DateTime64(3),
    fold_at DateTime64(3),
    updated_at DateTime64(3)
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY table_name
SETTINGS non_replicated_deduplication_window = 1000;
