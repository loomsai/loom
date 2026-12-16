-- Whether a registered source's query log is read to draft definitions
-- (docs/architecture/definition-drafts.md).
--
-- loom.query_history_sources.query_log: 1 for a drafting source, 0 for a source
-- registered for schema checks only, which the drafting worker never reads. Every stored
-- registration reads 1 and keeps its behaviour. The server stores 0 only once every live
-- replica runs this migration, because an older replica's worker reads every live row.
ALTER TABLE loom.query_history_sources ADD COLUMN IF NOT EXISTS query_log UInt8 DEFAULT 1;
