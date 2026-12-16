-- The run and principal behind an agent's usage label, and the credit each row counts.
--
-- run.complete, memory.outcome and memory.outcome_run stamp `run_id` and `actor` on the
-- used / evidence / harm events they write; every other event leaves them ''. A
-- retraction (run.retract_credit) appends, per label, an event of the opposite count
-- that keeps the label's run, actor and `credited_at`, so the totals view sums the two
-- to zero and both stay in the ledger. A label's `credited_at` is its own `ts`, the
-- default, which existing rows and the build before this one read and write.
--
-- A run's labels are found by (org, namespace, run_id), a window's by the principal
-- that posted them (`actor`); each index skips the granules of the server's events
-- (recalls) that make up most of the table. A window also skips by `credited_at`, which
-- is a row's own `ts` except on a compensation: in the months after the window it reads
-- only the granules holding a compensation of one of its labels. Parts written before
-- this migration carry no index, and a month merged to its final parts is normally never
-- merged again: a read that reaches such a month (the run form from the epoch, a window
-- over it, a user erasure's read of the org) reads it in full on every call, about 1 MB
-- and under 1 ms a million rows.
ALTER TABLE loom.memory_usage_events
    ADD COLUMN IF NOT EXISTS run_id String DEFAULT '',
    ADD COLUMN IF NOT EXISTS actor LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS credited_at DateTime DEFAULT ts;
ALTER TABLE loom.memory_usage_events
    ADD INDEX IF NOT EXISTS run_id_bloom_idx run_id TYPE bloom_filter(0.01) GRANULARITY 1,
    ADD INDEX IF NOT EXISTS actor_bloom_idx actor TYPE bloom_filter(0.01) GRANULARITY 1,
    ADD INDEX IF NOT EXISTS credited_at_minmax credited_at TYPE minmax GRANULARITY 1;
