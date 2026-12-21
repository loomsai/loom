-- The archive import jobs of chat sources (docs/architecture/document-sources.md,
-- "Archive import"). One row per job (`row_kind` 'job'), created by the dry run and
-- written after that only by the sync worker. One row per decision a person made on the
-- job ('preview', 'confirm', 'cancel', 'undo_preview', 'undo'), written only by the
-- archive import op. One 'index' row per job, written only by the sync worker: the
-- cross-day thread index of the channel the import is reading, so a large channel's
-- index survives from one turn to the next. Each row has a single writer, so a person's
-- cancel never loses to a progress write. Holds ids, counts, channel ids and names,
-- message timestamps, upload part hashes and the deciding subjects; no message text.
-- Deleted with the namespace by the archive_imports.delete step, which also blanks a
-- user's subject on a user erasure; never by a TTL. Written only once every live process
-- runs this file (ARCHIVE_IMPORT_MIGRATION).
CREATE TABLE IF NOT EXISTS loom.knowledge_source_archive_imports
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_name` LowCardinality(String),
    `source_id` UUID,
    -- 'ai_' and 24 hex of a random UUID
    `job_id` String,
    -- job | preview | confirm | cancel | undo_preview | undo | index
    `row_kind` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    -- job rows: previewing | previewed | refused | running | done | failed | cancelled
    -- | undoing | undone
    `state` LowCardinality(String) DEFAULT '',
    -- job rows: the code a refusal or failure ended on
    `error` LowCardinality(String) DEFAULT '',
    -- job rows: why the import waits, '' when it does not
    `paused_reason` LowCardinality(String) DEFAULT '',
    `upload_ids` Array(UUID) DEFAULT [],
    `part_sha256` Array(String) DEFAULT [],
    `archive_bytes` UInt64 DEFAULT 0,
    -- the request's filter: channel ids ([] = every admitted channel), since, until
    `channels` Array(String) DEFAULT [],
    `since` Nullable(DateTime64(3, 'UTC')),
    `until` Nullable(DateTime64(3, 'UTC')),
    -- the archive's workspace, once read
    `team_id` String DEFAULT '',
    -- JSON counts of the dry run (job rows) or of the undo preview (undo_preview rows)
    `preview` String DEFAULT '{}',
    `preview_sha256` String DEFAULT '',
    `expires_at` Nullable(DateTime64(3, 'UTC')),
    -- JSON counts of the run so far; an undo's figures under the key "undo", the channels
    -- that changed since the preview under "changed_channels", and the reason code of an
    -- error under "error_reason"
    `counts` String DEFAULT '{}',
    -- JSON: where the import resumes ({channel, member, phase, failures}; an undo's
    -- {after, undo_of, undo_from, undo_started_at}); on the index row
    -- {channel, member, index: {thread ts: [root day or '', reply days]}}
    `checkpoint` String DEFAULT '{}',
    -- decision rows: who decided, the hash they confirmed, and why ('superseded',
    -- 'cancelled', 'source_removed')
    `decided_by` String DEFAULT '',
    `decided_sha256` String DEFAULT '',
    `reason` LowCardinality(String) DEFAULT '',
    `started_at` Nullable(DateTime64(3, 'UTC')),
    `ended_at` Nullable(DateTime64(3, 'UTC')),
    `created_at` DateTime64(3, 'UTC') DEFAULT now64(3),
    `changed_at` DateTime64(3, 'UTC') DEFAULT now64(3),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9)))
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, source_name, job_id, row_kind)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;
