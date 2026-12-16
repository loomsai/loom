-- The row links of a fact, read by fact. Both link tables are sorted by `memory_id`,
-- the order a write and an erasure ask in; a read that asks which rows link a triple or
-- a pair gets a second copy of each part sorted by the fact, so it reads the fact's key
-- range and not the namespace's links through the skip index.
--
-- The two settings come first: a ReplacingMergeTree refuses a projection without
-- `deduplicate_merge_projection_mode`, and a lightweight delete is refused on a table
-- with a projection without `lightweight_mutation_projection_mode`. `rebuild` keeps
-- the projection equal to the rows a merge or a delete leaves.
--
-- MATERIALIZE writes the projection into the parts stored before this file; parts
-- written after ADD carry it from their insert. Every statement can run again.
ALTER TABLE loom.entity_triple_rows
    MODIFY SETTING deduplicate_merge_projection_mode = 'rebuild',
                   lightweight_mutation_projection_mode = 'rebuild';

ALTER TABLE loom.entity_triple_rows ADD PROJECTION IF NOT EXISTS by_fact
(
    SELECT *
    ORDER BY org, namespace, subject, relation, object, memory_id, content_sha256
);

ALTER TABLE loom.entity_triple_rows MATERIALIZE PROJECTION by_fact;

ALTER TABLE loom.entity_edge_rows
    MODIFY SETTING deduplicate_merge_projection_mode = 'rebuild',
                   lightweight_mutation_projection_mode = 'rebuild';

ALTER TABLE loom.entity_edge_rows ADD PROJECTION IF NOT EXISTS by_fact
(
    SELECT *
    ORDER BY org, namespace, entity_a, entity_b, memory_id, content_sha256
);

ALTER TABLE loom.entity_edge_rows MATERIALIZE PROJECTION by_fact;
