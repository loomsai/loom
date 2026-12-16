-- Draft cases of a regression suite (docs/architecture/regression-suites.md,
-- `knowledge.suites.add_draft`).
--
-- loom.knowledge_suite_drafts: one row per draft a writer filed for the suite that covers
-- a memory key, and one more per dismissal. A row is only inserted. `content` holds the
-- draft as one case in canonical JSON; a row with an empty `content` dismisses the draft
-- of its `case_id`. A draft is pending while no row of its id is a dismissal and no
-- revision of its suite holds its id, so a read joins `loom.knowledge_suites` and no
-- row is written when a maintainer publishes the case. A read names one namespace, the
-- head of the sort key. Rows leave with their namespace's erasure. A build that predates
-- this table never reads it.
CREATE TABLE IF NOT EXISTS loom.knowledge_suite_drafts
(
    `org` LowCardinality(String),
    `namespace` String,
    `suite` String,
    -- The id the server issued: 'draft-' and 12 hex characters.
    `case_id` String,
    -- The draft as one case in canonical JSON (sorted keys, compact); '' on a dismissal.
    `content` String,
    -- The actor that filed the draft, or that dismissed it, from its token.
    `drafted_by` String,
    `drafted_at` DateTime64(3, 'UTC')
)
ENGINE = MergeTree
ORDER BY (org, namespace, suite, case_id, drafted_at)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;
