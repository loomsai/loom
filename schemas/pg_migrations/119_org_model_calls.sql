-- Each org's model-call switch under the Postgres authority (server/core/pg_model_calls.py):
-- one row per org that was ever set, no row meaning enabled, copied once from the
-- ClickHouse table of the same name by the upgrade's one-time step. The ClickHouse
-- `version` column has no counterpart: an upsert replaces the org's row under its lock.
-- No content: the switch, the lock, who set them and the admin's note.
CREATE TABLE IF NOT EXISTS loom.org_model_calls (
    org text COLLATE "C" PRIMARY KEY,
    enabled boolean NOT NULL,
    reason text NOT NULL,
    updated_by text NOT NULL,
    updated_at timestamptz NOT NULL,
    locked boolean NOT NULL,
    locked_by text NOT NULL
);
-- The orgs switched off, which every process reads at each refresh of its copy.
CREATE INDEX IF NOT EXISTS org_model_calls_off ON loom.org_model_calls (org) WHERE NOT enabled;
