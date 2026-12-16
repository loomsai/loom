-- Agents' proposed edits held for a person under Agent drafts
-- (docs/features/living-documents.md#agent-drafts). One row per draft version; `content` is the
-- agent's proposed text, never served to readers, search or any other read leg. The identity
-- tuple and `actor` are the author's. `clears`, `keeps_open` and `anchor_commits` are the
-- publish dry run of that version: the (mark, part) pairs publishing closes, the marks it
-- leaves open, and the commit each code namespace was anchored at. No TTL: a TTL drops one
-- version and FINAL would then serve an older `open` one. Decided and outdated drafts are
-- deleted whole, every version at once, 30 days after their decision by the
-- knowledge_retired_purge worker; erasure deletes any state. No build before this one reads or
-- writes the table.
CREATE TABLE IF NOT EXISTS loom.document_drafts
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_uri` String,
    `draft_id` UUID,
    `agent` LowCardinality(String) DEFAULT '-',    -- the author's identity tuple
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String,                                -- the author (process:... for an agent)
    `token_creator` String DEFAULT '',             -- the creator of the author's token
    `title` String DEFAULT '',
    `description` String DEFAULT '',
    `content` String,
    `tags` Array(LowCardinality(String)) DEFAULT [],
    `metadata` String DEFAULT '{}',
    `source_class` LowCardinality(String) DEFAULT '',
    `content_sha256` String,                       -- as loom.documents computes it (title + text)
    `change_note` String DEFAULT '',
    `base_revision` UInt64,                        -- 0: a document no write numbered
    `replaces` Array(String) DEFAULT [],           -- with base 0, what a new address replaces
    `derived_from` String DEFAULT '',              -- JSON as sent; '' when the write sent none
    `state` Enum8('open' = 1, 'outdated' = 2, 'published' = 3, 'rejected' = 4),
    `state_note` String DEFAULT '',
    `decided_by` String DEFAULT '',
    `decided_channel` LowCardinality(String) DEFAULT '',
    `decided_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `published_revision` UInt64 DEFAULT 0,
    `clears` Array(Tuple(mark_id String, part_key String)) DEFAULT [],
    `keeps_open` Array(String) DEFAULT [],
    `anchor_commits` Array(Tuple(code_namespace String, commit String)) DEFAULT [],
    `created_at` DateTime64(3),
    `updated_at` DateTime64(3),
    `version` UInt64,
    INDEX idx_doc_drafts_actor actor TYPE bloom_filter GRANULARITY 1
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, source_uri, draft_id)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;

-- loom.documents.change_note: what the revision's write changes and why (up to 500
-- characters, as sent); published_by: the person who published the revision from an agent's
-- draft ('' for a direct write). Neither is carried to the next revision: a write that sends
-- no note stores ''.
ALTER TABLE loom.documents
    ADD COLUMN IF NOT EXISTS `change_note` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `published_by` String DEFAULT '';
