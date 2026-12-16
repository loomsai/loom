-- The marks of document sections that may be stale because the code their anchors name
-- changed (docs/architecture/living-documents.md). Three tables, one job each:
-- document_open_marks holds the open mark of each section and cause now (every "what is
-- open" read; a close writes a tombstone, purged after seven days), document_marks every
-- version of every episode, open and closed (per-document history; relocation rewrites
-- section_key in place), document_mark_events one row per repository entering or leaving
-- an episode and per part closed (trend, precision and 24-hour counts; month partitions
-- expire after 400 days). Every row carries the document's identity tuple; the parts hold
-- declarations, which are document text: the erasure census counts every version.
-- No build before this one reads or writes the tables.
CREATE TABLE IF NOT EXISTS loom.document_open_marks
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_uri` String,
    `section_key` String,                          -- '' document level
    `cause` Enum8('code' = 1, 'source' = 2),
    `mark_id` UUID,                                -- the open episode
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',                     -- the act that wrote this version
    `section_path` Array(String) DEFAULT [],
    `repo_ids` Array(String) DEFAULT [],           -- code: the repositories of the open parts, sorted; [] for a source mark
    `code_namespaces` Array(String) DEFAULT [],    -- parallel to repo_ids: each repository's trunk code namespace
    `worst_state` Enum8('moved' = 1, 'changed' = 2, 'unresolved' = 3, 'missing' = 4,
                        'revised' = 5, 'deleted' = 6, 'gone' = 7, 'returned' = 8),
    `demotes` UInt8 DEFAULT 0,
    `sorts_last` UInt8 DEFAULT 0,                  -- every open part is moved, returned or a labelled body change
    `returned_only` UInt8 DEFAULT 0,               -- every open part is `returned`: served fresh
    `first_commit` String DEFAULT '',
    `latest_commit` String DEFAULT '',
    `latest_commit_author` String DEFAULT '',
    `section_sha256` String DEFAULT '',
    `parts` String DEFAULT '[]',                   -- JSON list of marks.Part
    `opened_at` DateTime64(3),
    `oldest_alarm_at` Nullable(DateTime64(3)) DEFAULT NULL,  -- earliest opening of an open part that is not returned
    `changed_at` DateTime64(3),
    `tombstoned_at` Nullable(DateTime64(3)) DEFAULT NULL,    -- the episode closed
    `version` UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, source_uri, section_key, cause)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;

CREATE TABLE IF NOT EXISTS loom.document_marks
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_uri` String,
    `section_key` String,                          -- '' document level
    `cause` Enum8('code' = 1, 'source' = 2),
    `mark_id` UUID,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',                     -- the act that wrote this version
    `section_path` Array(String) DEFAULT [],
    `repo_ids` Array(String) DEFAULT [],           -- code: the repositories of the open parts, of every part once closed
    `code_namespaces` Array(String) DEFAULT [],    -- parallel to repo_ids
    `open` UInt8,
    `worst_state` Enum8('moved' = 1, 'changed' = 2, 'unresolved' = 3, 'missing' = 4,
                        'revised' = 5, 'deleted' = 6, 'gone' = 7, 'returned' = 8),
    `demotes` UInt8 DEFAULT 0,
    `sorts_last` UInt8 DEFAULT 0,
    `first_commit` String DEFAULT '',
    `latest_commit` String DEFAULT '',
    `latest_commit_author` String DEFAULT '',
    `section_sha256` String DEFAULT '',            -- the section's trunk body hash as of this version
    `parts` String DEFAULT '[]',                   -- JSON list of marks.Part
    `opened_at` DateTime64(3),
    `changed_at` DateTime64(3),
    `closed_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `closed_how` LowCardinality(String) DEFAULT '',
    `closed_by` String DEFAULT '',
    `closed_channel` LowCardinality(String) DEFAULT '',
    `version` UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, source_uri, cause, mark_id)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;

CREATE TABLE IF NOT EXISTS loom.document_mark_events
(
    `org` LowCardinality(String),
    `repo_id` String DEFAULT '',                   -- part_closed: the part's repository; opened/closed: the repository
                                                   -- that entered or left the episode's open repositories; '' source
    `day` Date,                                    -- toDate(at), UTC
    `namespace` LowCardinality(String),
    `source_uri` String,
    `mark_id` UUID,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',                     -- the act's actor
    `at` DateTime64(3),
    `cause` Enum8('code' = 1, 'source' = 2),
    `event` Enum8('opened' = 1, 'closed' = 2, 'part_closed' = 3),
    `code_namespace` LowCardinality(String) DEFAULT '',
    `opened_at` DateTime64(3),                     -- the episode's (opened, closed) or the part's (part_closed) opening
    -- part_closed only
    `channel` LowCardinality(String) DEFAULT '',
    `kind` LowCardinality(String) DEFAULT '',      -- symbol | file | glob | derived_from
    `def_kind` LowCardinality(String) DEFAULT '',  -- leaf | container | ''
    `state` LowCardinality(String) DEFAULT '',
    `change_kind` LowCardinality(String) DEFAULT '',
    `how` LowCardinality(String) DEFAULT '',
    `closer` LowCardinality(String) DEFAULT '',    -- mirror | person | agent | worker (cli_unattended counts as agent)
    `expected_revision_predates_mark` UInt8 DEFAULT 0,  -- diagnostic only: a guarded close whose expected_revision was written before the part opened
    `format_only` UInt8 DEFAULT 0                  -- a text_changed close whose section's visible word tokens did not
                                                   -- change: formatting or a hidden passage only
)
ENGINE = MergeTree
PARTITION BY toYYYYMM(day)
ORDER BY (org, repo_id, day, namespace, source_uri, mark_id)
TTL day + INTERVAL 400 DAY
SETTINGS index_granularity = 8192, ttl_only_drop_parts = 1, non_replicated_deduplication_window = 1000;
