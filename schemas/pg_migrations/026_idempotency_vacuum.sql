-- The memory retention worker (`pg_retention_sweep`) sweeps loom.idempotency in expiry
-- order, every key deleted once its retention passes: vacuumed as a queue, by a fixed
-- count of dead rows, and its TOAST table (the stored answers) the same way. No cost
-- settings: it stays in the shared autovacuum cost balance at the cell's rate.
-- fillfactor 90 keeps room on a page for the new version of a key's update (its answer,
-- a lease renewal), so it stays beside the keys claimed with it; it applies to pages
-- written after this file runs, with no rewrite. Last of the four files: an
-- anti-wraparound vacuum, which does not yield to this lock, is likeliest on this table.
ALTER TABLE loom.idempotency SET (
    fillfactor = 90,
    autovacuum_vacuum_scale_factor = 0,
    autovacuum_vacuum_threshold = 1000,
    toast.autovacuum_vacuum_scale_factor = 0,
    toast.autovacuum_vacuum_threshold = 1000
);
