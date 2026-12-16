-- The content checks of the document check (knowledge.inspect near_duplicate_sections,
-- document_over_budget, section_over_budget). `check_off`: a document's own switch
-- (knowledge.update_metadata check), 1 keeps it out of the content checks; every write
-- carries it from the row it replaces, and a build that predates the column keeps it
-- through server/core/rmt_carry.py. `content_bytes` and `section_bytes`: the UTF-8 size of
-- the parsed text and of each section's body, parallel to `sections`. A build before this
-- one writes neither and an older parse_version: readers trust the sizes from parse
-- version 6 on.
ALTER TABLE loom.documents ADD COLUMN IF NOT EXISTS `check_off` UInt8 DEFAULT 0;
ALTER TABLE loom.document_parses
    ADD COLUMN IF NOT EXISTS `content_bytes` UInt32 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `section_bytes` Array(UInt32) DEFAULT [];
