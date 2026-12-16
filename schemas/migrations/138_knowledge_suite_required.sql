-- Whether a regression suite's checks are required to accept a proposal
-- (docs/architecture/regression-suites.md, `knowledge.suites.publish`).
--
-- loom.knowledge_suites.required: 1 when the revision requires satisfied checks to accept
-- a proposal on a key the suite covers, 0 when it does not, and -1 when the revision does
-- not state it. A build that predates this column names no value for it, so its revisions
-- hold -1 and leave the requirement as the newest revision that states one left it: a
-- publish through that build never turns a requirement off. A read takes the newest
-- stated value at or below the revision it reads.
ALTER TABLE loom.knowledge_suites ADD COLUMN IF NOT EXISTS `required` Int8 DEFAULT -1;
