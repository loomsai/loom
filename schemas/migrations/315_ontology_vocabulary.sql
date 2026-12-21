-- Vocabulary fields of loom.namespace_ontology entries (docs/architecture/team-vocabulary.md):
-- usage notes and declared code refs on every kind, `transitive` on relation verbs.
-- A code ref is stored as '<repo_id>:<path>[#<symbol>]' (repo_id: 10 hex). Writes of these
-- fields wait for every live replica to run this file (VOCABULARY_MIGRATION); a build
-- before it ignores them. The table holds no memory content (census NO_MEMORY_CONTENT).
ALTER TABLE loom.namespace_ontology
    -- operational facts about the term, at most 300 characters
    ADD COLUMN IF NOT EXISTS `usage_notes` String DEFAULT '',
    -- at most 8 declared refs, id form
    ADD COLUMN IF NOT EXISTS `code_refs` Array(String) DEFAULT [],
    -- relation_verb: A r B and B r C imply A r C for a closure walk; 0 elsewhere
    ADD COLUMN IF NOT EXISTS `transitive` UInt8 DEFAULT 0,
    -- 0 while the entry has never been accepted (created pending, or a tune draft
    -- rejected); a row written before this file, or by a build before it, reads 1, since
    -- its history is unknown, and restores as accepted
    ADD COLUMN IF NOT EXISTS `ever_accepted` UInt8 DEFAULT 1;
