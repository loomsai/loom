-- The documents a regression suite covers, by address, and what a suite result is about
-- (docs/architecture/regression-suites.md, `knowledge.suites.publish`).
--
-- loom.knowledge_suites.source_uris, source_uri_prefixes: the document addresses and
-- address prefixes in force after a revision that states a document selection, sorted,
-- each once. documents_stated: 1 on such a revision and -1 on one that states none. A
-- build that predates these columns names no value for them, so its revisions hold the
-- defaults and leave the selection as the newest revision that states one left it: a
-- publish through that build never drops a document. A read takes the selection of the
-- newest stating revision at or below the revision it reads.
ALTER TABLE loom.knowledge_suites
    ADD COLUMN IF NOT EXISTS `source_uris` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `source_uri_prefixes` Array(String) DEFAULT [],
    ADD COLUMN IF NOT EXISTS `documents_stated` Int8 DEFAULT -1;

-- loom.knowledge_suite_results.target_kind: 'memory' for a result about a memory key,
-- the value of every row that names none, and 'document' for a result about a document,
-- whose address is stored in memory_key.
ALTER TABLE loom.knowledge_suite_results
    ADD COLUMN IF NOT EXISTS `target_kind` LowCardinality(String) DEFAULT 'memory';
