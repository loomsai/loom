-- The sources a document was built from (docs/architecture/living-documents.md, "Built from").
-- document_links holds one row per edge version: a declaring document names a target address
-- and the revision it used. A target's address lives only on its edge rows (mark parts hold
-- edge ids); an erasure scrubs it from other namespaces' edges and deletes the rest.
-- document_link_targets is the reverse index, ordered by target: the view below fills it inside
-- every edge INSERT, so nothing else writes it. No build before this one reads or writes them.
CREATE TABLE IF NOT EXISTS loom.document_links
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),            -- the declaring document's
    `source_uri` String,                           -- the declaring document
    `kind` Enum8('derived_from' = 1, 'replaces' = 2),
    `edge_id` UUID,                                -- random at creation, kept while the link lives
    `agent` LowCardinality(String) DEFAULT '-',    -- the declaring document's identity tuple
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',                     -- the act that wrote this version
    `declared_by` Enum8('field' = 1, 'frontmatter' = 2),
    `target_namespace` LowCardinality(String) DEFAULT '',   -- '' once scrubbed by erasure
    `target_uri` String DEFAULT '',
    `target_key` UInt64 DEFAULT 0,                 -- first 8 bytes of sha256(org, namespace, uri), never 0; 0 scrubbed
    `target_user_id` String DEFAULT '',            -- the target head's user_id when last observed
    `target_revision` UInt64 DEFAULT 0,            -- derived_from: the revision named
    `target_sha256` String DEFAULT '',             -- derived_from: content_sha256 of that revision; '' unknown
    `state` Enum8('live' = 1, 'revised' = 2, 'deleted' = 3, 'gone' = 4),
    `target_revision_now` UInt64 DEFAULT 0,        -- the target revision at the last transition
    `checked_at` DateTime64(3) DEFAULT now64(3),   -- when this version was computed
    `tombstoned_at` Nullable(DateTime64(3)) DEFAULT NULL,   -- the link ended
    `version` UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, source_uri, kind, edge_id)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;

CREATE TABLE IF NOT EXISTS loom.document_link_targets
(
    `org` LowCardinality(String),
    `target_namespace` LowCardinality(String),
    `target_key` UInt64,                           -- never 0 here
    `kind` Enum8('derived_from' = 1, 'replaces' = 2),
    `namespace` LowCardinality(String),            -- the declaring document's
    `source_uri` String,
    `edge_id` UUID,
    `agent` LowCardinality(String) DEFAULT '-',    -- the declaring document's identity tuple, as the edge row
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',
    `target_user_id` String DEFAULT '',
    `tombstoned_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `version` UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, target_namespace, target_key, kind, namespace, source_uri, edge_id)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;

CREATE MATERIALIZED VIEW IF NOT EXISTS loom.document_link_targets_mv TO loom.document_link_targets
AS SELECT org, target_namespace, target_key, kind, namespace, source_uri, edge_id,
          agent, user_id, session_id, actor, target_user_id, tombstoned_at, version
FROM loom.document_links
WHERE target_key != 0;                             -- a scrubbed version names nothing
