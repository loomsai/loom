-- The document revision a review read (docs/architecture/stewardship.md): every write of
-- a document's text numbers a new revision, so a head at a later revision with the
-- reviewed hash says the text was stored again since the review. -1 on an `assign` row,
-- on a memory's review and on a row written without the column.
ALTER TABLE loom.stewardship_events
    ADD COLUMN IF NOT EXISTS `target_revision` Int64 DEFAULT -1;
