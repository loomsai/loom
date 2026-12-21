-- A namespace's attribution opt-out list on the registry's head, as on its ClickHouse
-- mirror (schemas/migrations/305_attribution_opt_out.sql): a JSON array of hashed entries.
-- A write changes it only once every live process runs the build that knows it
-- (attribution_optout.ATTRIBUTION_OPT_OUT_MIGRATION).
ALTER TABLE loom.namespaces ADD COLUMN IF NOT EXISTS attribution_opt_out text NOT NULL DEFAULT '[]';
