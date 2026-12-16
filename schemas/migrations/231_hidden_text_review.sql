-- A person's review of a document's hidden passages (docs/features/knowledge.md,
-- "Hidden text"). Sticky: every write carries them (documents.carry_sticky).
--
-- hidden_visible: passage hashes served to every reader although the original hid them.
-- hidden_visible_by / hidden_visible_at: the person who last set hidden_visible, and when.
-- hidden_reviewed: every detected passage hash the document held at that review; a later
--   passage outside it is "new hidden text since <hidden_visible_by> reviewed this".
ALTER TABLE loom.documents
    ADD COLUMN IF NOT EXISTS `hidden_visible` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `hidden_visible_by` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `hidden_visible_at` Nullable(DateTime64(3)) DEFAULT NULL,
    ADD COLUMN IF NOT EXISTS `hidden_reviewed` Array(String) DEFAULT [];
