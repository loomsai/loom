-- What the search behind a report with no target answered, as its caller reported it
-- (docs/architecture/knowledge-reports.md): JSON holding the request id, the op, the
-- abstain code, the term leg, the retrieval risk, the degraded notes and the hits the
-- caller named, each marked with whether the read record held it as the report was
-- filed. No query text and no digest of one. Empty on a report about a target and on a
-- report filed with no search.
ALTER TABLE loom.knowledge_reports
    ADD COLUMN IF NOT EXISTS `search` String DEFAULT '';
