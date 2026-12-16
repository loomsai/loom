-- With no router, an org's deletion (docs/architecture/cells.md, "Deleting an org"): when
-- org.delete moved the org to `deleting` and when the org_delete job moved it to
-- `deleted`, and the job's record of each deletion.
ALTER TABLE loom.org_directory
    ADD COLUMN IF NOT EXISTS deleting_at Nullable(DateTime64(3)),
    ADD COLUMN IF NOT EXISTS deleted_at Nullable(DateTime64(3));

-- One row per deletion, rewritten whole at the next version by the job alone (it runs
-- under its worker lease): where the deletion is and what it waits for. Org names and
-- times; kept as long as the org's tombstone.
CREATE TABLE IF NOT EXISTS loom.org_deletions
(
    org String,
    -- when the job first read the org in `deleting`; the stop wait counts from it
    stop_from DateTime64(3),
    -- the largest pass deadline among the enabled workers, in seconds (D)
    d_s Float64,
    step LowCardinality(String),
    -- JSON: the tables a stuck deletion still holds rows in
    cursor String,
    -- when the step may run
    quiet_at Nullable(DateTime64(3)),
    rounds UInt8,
    -- JSON: the org's meter totals per month and meter, read before its meter rows went
    final_sums String,
    completed_at Nullable(DateTime64(3)),
    version UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY org
SETTINGS non_replicated_deduplication_window = 1000;
