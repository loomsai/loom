-- Commits write `loom.memory_journal` alone from this file on: no build that runs on it
-- writes `loom.memory_revisions`, whose rows wait to be emptied
-- (docs/architecture/storage-authority.md, "The journal and the vector stage"). A delivery
-- points at its journal row by `committed_at`, so its foreign key to the revisions goes,
-- and an erasure deletes the delivery itself. `committed_at` becomes NOT NULL in a process
-- that migrates (`loom migrate`, or a boot with `LOOM_BOOT_MIGRATE` on), once each delivery
-- an older build wrote points at the journal (`pg_journal.require_commit_times`).
ALTER TABLE loom.memory_deliveries DROP CONSTRAINT memory_deliveries_org_namespace_seq_fkey;

-- Nothing reads the revisions' payload index once the payload clearing pass is gone.
DROP INDEX loom.memory_revisions_payload;

-- The newest commit time of a namespace's rows a dropped journal partition held: the journal
-- is then the only dated record of a memory write, so `loom reconcile` refuses an erasure
-- whose scope the journal dropped writes of after it completed (`steps_pg.pg_written_after`).
-- NULL for a floor migration 067 started, below which the revisions keep their own rows.
ALTER TABLE loom.memory_journal_floor
    ADD COLUMN IF NOT EXISTS through_committed_at timestamptz;
