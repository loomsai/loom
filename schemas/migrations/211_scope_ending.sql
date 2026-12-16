-- Where a captured memory applies (docs/architecture/memory-architecture.md#scoped-memories).
-- The pipeline stamps a session or branch scope tag only once every replica runs this
-- migration (`fact_scope.SCOPE_MIGRATION`): an older build has none of the one-scope rules
-- and could fold an everywhere write into a scoped row.
-- The ended-session read finds a session's runs by `session_id`, outside the
-- `(org, namespace, run_id)` key. Old parts are read by the key prefix until they merge.
ALTER TABLE loom.agent_runs
    ADD INDEX IF NOT EXISTS session_id_bloom_idx session_id TYPE bloom_filter(0.01) GRANULARITY 1;
