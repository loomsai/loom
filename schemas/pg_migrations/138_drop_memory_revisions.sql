-- No build reads or writes `loom.memory_revisions`, which migration 137 emptied: the journal
-- is the one record of a revision Postgres keeps (docs/architecture/storage-authority.md,
-- "The journal and the vector stage"). The table goes with its indexes and its metadata
-- trigger, then the trigger's function.
DROP TABLE IF EXISTS loom.memory_revisions;
DROP FUNCTION IF EXISTS loom.revision_metadata();
