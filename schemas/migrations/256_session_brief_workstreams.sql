-- Each revision names the repository and branch its save came from, filled by the view from
-- the head row every build writes; revisions written before this read ''.
ALTER TABLE loom.session_brief_revisions
    ADD COLUMN IF NOT EXISTS `repo` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `branch` String DEFAULT '';

ALTER TABLE loom.session_brief_revisions_mv MODIFY QUERY
SELECT
    org,
    namespace,
    brief_key,
    revision,
    agent,
    user_id,
    session_id,
    head_sha,
    trigger,
    author,
    sections,
    rendered,
    events_total,
    source_chars,
    brief_chars,
    actor,
    updated_at,
    tombstoned_at,
    version,
    repo,
    branch
FROM loom.session_briefs;

-- A person's close or reopen of a workstream brief (`work/<name>`). No brief save writes
-- it, so no save of any build reopens a workstream. A mark counts only when it is no older
-- than the brief's `created_at`, so a name deleted and saved again reads open. Written by
-- session.brief_close once every live replica runs this migration: an older build's
-- erasure would leave a mark behind.
CREATE TABLE IF NOT EXISTS loom.session_brief_marks
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    -- the stored key, owner prefix included
    `brief_key` String,
    -- closed | open
    `state` LowCardinality(String),
    `actor` String DEFAULT '',
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `at` DateTime64(3),
    `version` UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, brief_key)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;
