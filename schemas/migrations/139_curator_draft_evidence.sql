-- Where a review candidate's text comes from (docs/architecture/curator.md#drafted-answers).
--
-- `evidence` is a pointer as JSON, written for a `curator_draft` candidate only: the kind
-- and key of the shared document the draft cites, that document's version and content
-- hash, the keys to check again before the draft is accepted, and the pass that drafted
-- it. It never holds a quote or a passage. '' for every other candidate and for a row
-- written before this file. Additive: a running pod of the previous build reads the
-- table by column name and writes a row without the column, which leaves ''.
ALTER TABLE loom.learnings_queue
    ADD COLUMN IF NOT EXISTS `evidence` String DEFAULT '';
