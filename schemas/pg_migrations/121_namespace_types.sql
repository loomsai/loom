-- The memory types each namespace declares, under the Postgres authority
-- (server/core/pg_namespace_types.py): one row per (org, namespace, memory_type), written
-- whole as an insert replaces it in ClickHouse, copied once from the ClickHouse table of
-- the same name by the upgrade's one-time step, which leaves that table as it was. The two
-- counts carry the range of their ClickHouse UInt32 columns, so the copy takes every row.
-- No content: a type's retention, dedup threshold, hot quota and conflict policy.
CREATE TABLE IF NOT EXISTS loom.namespace_types (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    memory_type text COLLATE "C" NOT NULL,
    retention_days bigint NOT NULL DEFAULT 0 CHECK (retention_days BETWEEN 0 AND 4294967295),
    dedup_threshold real,
    hot_quota bigint NOT NULL DEFAULT 0 CHECK (hot_quota BETWEEN 0 AND 4294967295),
    conflict_policy text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (org, namespace, memory_type)
);
