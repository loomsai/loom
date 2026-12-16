-- The identities that hold a key, read by key. `loom.memory_versions` is sorted by the
-- identity tuple before the key, the order a read by key asks in. A read that names a
-- key and no identity (a read receipt names the namespace and the key) gets a second
-- copy of each part's key columns sorted by the key, so it reads the key's range and
-- not the namespace's history through the skip index
-- (docs/architecture/read-receipts.md).
--
-- The projection names identities and serves no version: the versions are then read
-- from the table's own order, so a row a merge has not folded yet or a delete has
-- masked answers as it does to every other read.
--
-- The two settings come first: a ReplacingMergeTree refuses a projection without
-- `deduplicate_merge_projection_mode`, and a lightweight delete is refused on a table
-- with a projection without `lightweight_mutation_projection_mode`. `rebuild` keeps
-- the projection equal to the rows a merge or a delete leaves.
--
-- MATERIALIZE writes the projection into the parts stored before this file; parts
-- written after ADD carry it from their insert. Every statement can run again.
ALTER TABLE loom.memory_versions
    MODIFY SETTING deduplicate_merge_projection_mode = 'rebuild',
                   lightweight_mutation_projection_mode = 'rebuild';

ALTER TABLE loom.memory_versions ADD PROJECTION IF NOT EXISTS by_key
(
    SELECT org, namespace, memory_key, agent, user_id, session_id
    ORDER BY org, namespace, memory_key, agent, user_id, session_id
);

ALTER TABLE loom.memory_versions MATERIALIZE PROJECTION by_key;
