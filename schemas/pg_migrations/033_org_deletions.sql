-- The org_delete job's record of each org deletion on this cell (docs/architecture/cells.md,
-- "Deleting an org"): where it is and what it waits for. A restore of this Postgres rewinds
-- it with loom.orgs, so the job runs a deletion the restore took back again. Org names,
-- times and counts; kept as long as the org's tombstone.
CREATE TABLE IF NOT EXISTS loom.org_deletions (
    org text COLLATE "C" PRIMARY KEY,
    -- When the job first read the org in `deleting`, on this Postgres's clock; the stop
    -- wait counts from it.
    stop_from timestamptz NOT NULL,
    -- The largest pass deadline among the enabled workers, in seconds (D).
    d_s double precision NOT NULL,
    step text NOT NULL,
    -- The batch walk's place, or the tables a stuck deletion still holds rows in.
    cursor jsonb,
    -- When the step may run: the publishers' quiet time, then the insert bound.
    quiet_at timestamptz,
    rounds integer NOT NULL DEFAULT 0,
    -- The org's meter totals per month and meter, read before its meter rows went.
    final_sums jsonb,
    completed_at timestamptz
);
