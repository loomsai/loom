-- The worker subject a namespace administrator assigned a document source to
-- (knowledge.source.worker_assign): the one identity whose token may sync the source
-- into its own namespace. '' for every other source and for a row written before this
-- file. Additive: a running pod of the previous build reads the table by column name and
-- writes a row without the column, which leaves '' and so matches no worker.
ALTER TABLE loom.knowledge_sources
    ADD COLUMN IF NOT EXISTS `worker_subject` String DEFAULT '';
