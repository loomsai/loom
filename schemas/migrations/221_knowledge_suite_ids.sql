-- The id of each suite row a build that also writes the row to Postgres sends
-- (schemas/pg_migrations/037_suites.sql): '' on a row a build that writes ClickHouse
-- alone sent, the only rows the Postgres authority reads from these tables
-- (docs/architecture/rolling-upgrades.md, "The regression suites in Postgres").
ALTER TABLE loom.knowledge_suites ADD COLUMN IF NOT EXISTS `id` String DEFAULT '';
ALTER TABLE loom.knowledge_suite_results ADD COLUMN IF NOT EXISTS `id` String DEFAULT '';
ALTER TABLE loom.knowledge_suite_drafts ADD COLUMN IF NOT EXISTS `id` String DEFAULT '';
