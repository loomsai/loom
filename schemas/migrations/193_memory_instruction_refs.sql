-- Which memories a repository's instruction files carry, which a review refused or kept, and
-- how far each namespace has been synced (memory.instructions_sync). One row per (org,
-- repository, namespace, memory).
-- `state` 'present': a line in a file agents load, on the default branch, ends with the
-- memory's marker at `content_sha8`; 'kept': present, and a reviewer kept the line when a
-- Loom PR proposed removing it; 'declined': the line was removed on the default branch, its
-- Loom PR was closed unmerged, a person's commit on the Loom branch removed it, or the
-- developer declined it; 'synced': the namespace's watermark row (memory_id all zeros), whose
-- `committed_at` is the newest default-branch commit applied in that namespace.
-- `declined_sha8`: a review declined the memory at this hash while the row's line stays on
-- the default branch (a declined rewrite); every write carries it over.
-- A 'declined' row with an empty `content_sha8` is an undone decline: every reader skips it.
-- `loaded_by`: the clients ('claude-code', 'codex') that load a file holding the marker.
-- `version` is server milliseconds, max(now, stored + 1), so a later write always wins; a
-- watermark row's is its `committed_at` in milliseconds, so the newest commit wins.
-- The identity columns copy the cited memory's, for erasure (`code_links.delete`).
-- No memory content: the marker is an id prefix and a hash prefix. No build before this one
-- reads or writes the table.
CREATE TABLE IF NOT EXISTS loom.memory_instruction_refs
(
    `org` LowCardinality(String),
    `repo_id` LowCardinality(String),
    `namespace` LowCardinality(String),
    `memory_id` UUID,
    `agent` LowCardinality(String) DEFAULT '',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `memory_key` String DEFAULT '',
    `repo_name` String DEFAULT '',
    `path` String DEFAULT '',
    `content_sha8` String DEFAULT '',
    `state` Enum8('present' = 1, 'declined' = 2, 'kept' = 3, 'synced' = 4),
    `declined_sha8` String DEFAULT '',
    `loaded_by` Array(LowCardinality(String)) DEFAULT [],
    `commit` String DEFAULT '',
    `committed_at` UInt32 DEFAULT 0,
    `version` UInt64,
    `observed_at` DateTime64(3) DEFAULT now64(3),
    INDEX idx_memory_instruction_refs_memory_id memory_id TYPE bloom_filter GRANULARITY 1
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, repo_id, namespace, memory_id)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;
