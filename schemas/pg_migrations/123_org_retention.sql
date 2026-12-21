-- Each org's default retention under the Postgres authority
-- (server/core/pg_org_retention.py): one row per org that set one, copied once from the
-- ClickHouse table of the same name by the upgrade's one-time step, which leaves that table
-- as it was. No ClickHouse mirror: the cell-wide retention passes bind the rows they read.
-- `version` is set by Postgres under the row lock, above the row it replaces. No content:
-- the days, their change times and who set them.
CREATE TABLE IF NOT EXISTS loom.org_retention (
    org text COLLATE "C" PRIMARY KEY,
    retention_days integer NOT NULL CHECK (retention_days BETWEEN 0 AND 65535),
    retention_changed_at timestamptz(3) NOT NULL,
    retention_lowered_at timestamptz(3) NOT NULL,
    retention_lengthened_at timestamptz(3) NOT NULL DEFAULT 'epoch',
    updated_by text NOT NULL,
    updated_at timestamptz(3) NOT NULL,
    version bigint NOT NULL
);
