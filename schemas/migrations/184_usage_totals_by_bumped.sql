-- The usage fold picks the memories each batch folds by the time their totals were
-- bumped. `loom.memory_usage_totals` is sorted by memory, so without a copy sorted by
-- `bumped_at` every batch aggregated the whole table. The projection holds each part's
-- identity and stamp sorted by the stamp: a batch reads its pick from it, then sums the
-- picked memories' rows through the table's own key
-- (docs/architecture/clickhouse.md#usage-fold).
--
-- The two settings come first: a SummingMergeTree refuses a projection without
-- `deduplicate_merge_projection_mode`, and a lightweight delete is refused on a table
-- with a projection without `lightweight_mutation_projection_mode`. `rebuild` keeps
-- the projection equal to the rows a merge or a delete leaves.
--
-- MATERIALIZE writes the projection into the parts stored before this file; parts
-- written after ADD carry it from their insert. Every statement can run again.
ALTER TABLE loom.memory_usage_totals
    MODIFY SETTING deduplicate_merge_projection_mode = 'rebuild',
                   lightweight_mutation_projection_mode = 'rebuild';

ALTER TABLE loom.memory_usage_totals ADD PROJECTION IF NOT EXISTS by_bumped
(
    SELECT org, namespace, memory_id, bumped_at
    ORDER BY bumped_at
);

ALTER TABLE loom.memory_usage_totals MATERIALIZE PROJECTION by_bumped;
