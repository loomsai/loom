-- The turn map of one revision of a meeting or chat document (docs/architecture/discussion-contract.md):
-- per turn its speaker, offsets, UTC time, char range in the unchanged text, permalink and
-- confidence; per revision its participants, topic, recording start and passcode-free link.
-- Written after the document's publish by the same write. Holds speaker names and
-- participant emails: the erasure census counts every row (namespace and user scopes).
-- No build before this one reads or writes the table.
-- Granules of 16 rows (the chunk_vectors precedent for wide rows): a row is up to ~40 KB, and
-- a hit page reads up to 50 scattered keys, one granule of each read column per key. The
-- setting is fixed at CREATE.
CREATE TABLE IF NOT EXISTS loom.discussion_turns
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    -- copied from the document row: an upload carries its uploader's user_id
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `source_uri` String,
    `revision` UInt64,
    `doc_id` UUID,
    -- meeting | chat
    `kind` LowCardinality(String),
    `item_type` LowCardinality(String),
    `item_time` Nullable(DateTime64(3, 'UTC')),
    -- turn | marker | section
    `time_precision` LowCardinality(String),
    `recording_start` Nullable(DateTime64(3, 'UTC')),
    -- passcode-free; '' when off or absent (served from here only)
    `recording_link` String DEFAULT '',
    -- transcript files the text was read from: > 1 after a stop and start, each playing
    -- from 0:00; 1 a single recording; 0 chat and Meet exports
    `recording_files` UInt16 DEFAULT 0,
    -- the one home of a meeting's topic
    `topic` String DEFAULT '',
    -- JSON [{name, email, store_id}]; emails are served to namespace admins only
    `participants` String DEFAULT '[]',
    -- lower-cased
    `participant_emails` Array(String) DEFAULT [],
    -- distinct `email:<lower>`, `slack_id:<lower>`, `name:<normalized name>`
    `speaker_keys` Array(String) DEFAULT [],
    `confidence_available` UInt8 DEFAULT 0,
    -- one element per turn, in turn order
    `turn_speaker` Array(String),
    -- index into participants, -1 unknown
    `turn_speaker_ref` Array(Int32),
    -- from the start of the turn's own recording file; -1 unknown (chat, section)
    `turn_start_ms` Array(Int64),
    -- the same file; -1 unknown (marker)
    `turn_end_ms` Array(Int64),
    -- the turn's recording file, 1-based by recording start; 0 chat and Meet exports
    `turn_file` Array(UInt16),
    `turn_said_at` Array(Nullable(DateTime64(3, 'UTC'))),
    -- in the document's text, in Unicode code points
    `turn_char_start` Array(UInt32),
    `turn_char_end` Array(UInt32),
    -- chat only
    `turn_permalink` Array(String),
    -- NaN when the format has none
    `turn_confidence` Array(Float32),
    -- char_start, char_end, score below the threshold at write time, offset ms into the
    -- turn's recording file (-1 unknown)
    `low_confidence` Array(Tuple(UInt32, UInt32, Float32, Int64)),
    `version` UInt64,
    INDEX speaker_keys_bloom speaker_keys TYPE bloom_filter(0.01) GRANULARITY 4
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, source_uri, revision)
SETTINGS index_granularity = 16, non_replicated_deduplication_window = 1000;
