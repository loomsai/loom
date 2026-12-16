-- The PR and issue references a memory's text names (docs/architecture/memory-architecture.md,
-- "Memories made stale by an event"). Written only by the memory_code_links worker. Holds
-- no item state: a read joins the PR-history mirror (code_gh_items, code_pr_history) by
-- code namespace and number, and decides from that and the memory's head whether the
-- memory is out of date. No memory text is stored: the cue is a class name, the ref a
-- number or a branch name.
CREATE TABLE IF NOT EXISTS loom.memory_event_refs
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `memory_id` UUID,
    -- the trunk code namespace the ref resolved in (the memory's own repository, or the
    -- one a full URL names); for a memory whose repository is not indexed here, its
    -- `repo:<id>` tag: such a row never marks and only reports coverage
    `code_namespace` LowCardinality(String),
    -- digits for a PR or issue number; a branch name always holds '/', '-' or '_', so the
    -- two never collide
    `ref` String,
    `agent` LowCardinality(String) DEFAULT '',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `memory_key` String,
    -- the in-flight wording beside the ref ('waiting', 'blocked', ...); '' for none
    `cue` LowCardinality(String) DEFAULT '',
    `cue_version` UInt16 DEFAULT 0,
    -- the memory's text, files, trunk and user the ref was made from
    `inputs_hash` String,
    -- when the memory's current text was first written (loom.memory_versions)
    `written_at` DateTime,
    `tombstoned_at` Nullable(DateTime) DEFAULT NULL,
    `version` UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, memory_id, code_namespace, ref)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;
