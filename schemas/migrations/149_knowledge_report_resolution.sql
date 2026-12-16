-- What a resolved report with no target points at: the memory or document that holds
-- the knowledge it asked for. `resolution_kind` is `memory`, `shared` or `document`,
-- `resolution_key` the memory key or the document's source URI, and `resolution_agent`
-- the agent of a `memory` row, which is stored under no user and no session. The revision
-- the server read there is in `resolution_revision`. All three are empty on a report
-- about a target, on an unresolved report and on a resolution written as words.
ALTER TABLE loom.knowledge_reports
    ADD COLUMN IF NOT EXISTS `resolution_kind` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `resolution_key` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `resolution_agent` LowCardinality(String) DEFAULT '';
