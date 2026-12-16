-- Lineage edges: one row per extractor decision and the document it was mined from
-- (docs/architecture/decision-lineage.md). Keyed like loom.memory; the bloom filters serve
-- "the decisions of document X" and a lookup by memory id (use_guidance). Written by the
-- extractor and the decision_cascade worker. Holds verified quotes (document text): the
-- erasure census counts it. No build before this one reads or writes the table.
CREATE TABLE IF NOT EXISTS loom.decision_sources
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),              -- the decision row's namespace
    `agent` LowCardinality(String),                  -- 'loom-decisions' only
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `memory_key` String,
    `doc_namespace` LowCardinality(String),          -- the cited document's namespace
    `source_uri` String,                             -- '' on a deleted edge
    `memory_id` UUID,
    `source_name` LowCardinality(String) DEFAULT '', -- `source:<name>` tag at write; '' none
    -- the cited revision's user_id (uploader; '-' a sync copy); '' unknown. The user
    -- erasure finds a user's edges by it after the documents are deleted.
    `doc_user_id` String DEFAULT '',
    `section` String DEFAULT '',                     -- the cited section heading
    `doc_revision` UInt64 DEFAULT 0,                 -- 0 unknown (backfilled edge)
    `origin` LowCardinality(String),                 -- meeting | chat | document | recorded
    `item_type` LowCardinality(String),              -- meeting_transcript | slack_thread | slack_channel_day | other_document
    `item_time` Nullable(DateTime64(3, 'UTC')),
    -- JSON, at most 6, outcome quote first: [{text (<= 600 chars), turn_id, speaker,
    -- offset_start_ms, offset_end_ms, said_at, permalink, recording_file, char_start, char_end}]
    `quotes` String DEFAULT '[]',
    `outcome_quote_sha256` String DEFAULT '',        -- sha256 of the normalized outcome quote
    `check_flags` String DEFAULT '[]',               -- JSON, at most 10; '[]' outside meetings
    `state` LowCardinality(String),                  -- live | retired | deleted | kept | refused
    `cause` LowCardinality(String) DEFAULT '',       -- why the document left; '' while live
    `kept_by` LowCardinality(String) DEFAULT '',     -- pinned | attested | edited | outcome | restored
    `pass_id` String DEFAULT '',
    `judged_version` UInt64 DEFAULT 0,               -- head version last judged; 0 unknown
    `changed_at` DateTime64(3, 'UTC') DEFAULT now64(3),
    `version` UInt64,
    INDEX source_uri_bloom source_uri TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX memory_id_bloom memory_id TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, agent, user_id, session_id, memory_key, doc_namespace, source_uri)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;
