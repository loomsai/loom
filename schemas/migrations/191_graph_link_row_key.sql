-- A row link names its row's sort key. `loom.entity_edge_rows` and
-- `loom.entity_triple_rows` say which memory row holds a pair or a triple by the row's
-- `memory_id`, which is no key of `loom.memory`; with `agent`, `session_id` and
-- `memory_key` beside the `user_id` a link already has, a read finds the row by
-- `(org, namespace, agent, user_id, session_id, memory_key)`.
--
-- The types are `loom.memory`'s. The default is '', which no stored row's session is
-- ('-' is the session of a row written without one). The columns stay outside the sort
-- key: both tables are ReplacingMergeTree with no version column, so a link inserted
-- again with its key replaces the stored copy at a merge.
--
-- ADD COLUMN changes metadata only: no mutation runs and no part is rewritten. A link
-- stored before this file, and one a build that names its columns without these three
-- inserts after it, reads with all three empty; the `by_fact` projection selects every
-- column and serves them from parts written before and after. No statement here or
-- later materializes a column or a projection on these tables: that writes the columns
-- into older parts and leaves their projection without them.
ALTER TABLE loom.entity_edge_rows
    ADD COLUMN IF NOT EXISTS `agent` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `session_id` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `memory_key` String DEFAULT '';

ALTER TABLE loom.entity_triple_rows
    ADD COLUMN IF NOT EXISTS `agent` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `session_id` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `memory_key` String DEFAULT '';
