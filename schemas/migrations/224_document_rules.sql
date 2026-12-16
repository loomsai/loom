-- A namespace's document rules (docs/architecture/living-documents.md): the repository its
-- documents' names live in when nothing in a document says so, and whether automatic
-- anchors are on, with who last switched them. One row per namespace, read once a parse.
-- Kept apart from loom.namespaces, which namespace.register rewrites whole on every build.
-- No build before this one reads or writes the table.
CREATE TABLE IF NOT EXISTS loom.document_rules
(
    `org` LowCardinality(String),
    `namespace` String,
    `agent` LowCardinality(String) DEFAULT '-',    -- the last setter's identity tuple
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `document_repo` String DEFAULT '',             -- a repository id; '' none
    `document_repo_ref` String DEFAULT '',         -- document_repo as the admin wrote it, a URL
                                                   -- reduced to host/owner/name
    `document_auto_anchors` UInt8 DEFAULT 1,
    `auto_anchors_set_by` String DEFAULT '',
    `auto_anchors_set_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `auto_anchors_channel` LowCardinality(String) DEFAULT '',
    `updated_by` String DEFAULT '',
    `updated_at` DateTime64(3) DEFAULT now64(3),
    `version` UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;
