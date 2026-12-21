-- A namespace's archive date, the namespaces that replace it and the factor a down-ranked
-- search hit of it is multiplied by (NULL: the deployment's setting), on the registry's
-- head as on its ClickHouse mirror (schemas/migrations/304_source_lifecycle.sql). A write
-- sets them only once every live process runs the build that knows them
-- (namespace_lifecycle.LIFECYCLE_MIGRATION).
ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS archived_on date;
ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS preferred_namespaces text[] NOT NULL DEFAULT '{}';
ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS archived_down_rank_factor real;
