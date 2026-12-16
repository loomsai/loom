-- What Loom derived from one revision of a document's text (docs/architecture/living-documents.md):
-- its sections with their keys and hashes, its repository scope, its frontmatter
-- properties and the warnings its anchors drew. One row per document; a reader trusts it
-- only when its content_sha256 (doc_version for a row without one) matches the live
-- document. Written inside the document's claim after the publish, so a failed write never
-- becomes the next write's previous revision. Holds section paths and frontmatter values,
-- which are document text: the erasure census counts every version.
-- No build before this one reads or writes the table.
CREATE TABLE IF NOT EXISTS loom.document_parses
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_uri` String,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',
    -- the document version this row was derived from, and what it was derived under
    `doc_version` UInt64,
    `revision` UInt64 DEFAULT 0,
    `content_sha256` String DEFAULT '',
    `parse_version` UInt16 DEFAULT 1,
    `rules_digest` String DEFAULT '',
    -- SHA-256 of the inputs beside the text that decide scope and policy (the repo: tags)
    `inputs_sha256` String DEFAULT '',
    -- repository scope
    `repo_ids` Array(String) DEFAULT [],
    `scope_via` Enum8('none' = 0, 'trunk' = 1, 'tag' = 2, 'frontmatter' = 3, 'default' = 4) DEFAULT 'none',
    -- the loom-repo: value as written, which names the repository to a caller who cannot read it
    `scope_ref` String DEFAULT '',
    `auto_anchors` UInt8 DEFAULT 0,
    -- every section, in text order; the preamble's key is '^'
    `sections` Array(Tuple(
        key String,
        path Array(String),
        ordinal UInt16,
        depth UInt8,
        start UInt32,
        end UInt32,
        body_sha256 String,
        anchor_id String,
        -- '' unless the own body is empty: then the hash of the section with its subsections
        subtree_sha256 String,
        -- 16 hex: the hash of the section's visible word tokens only
        token_sha256 String)) DEFAULT [],
    -- frontmatter
    `properties` Map(String, String) DEFAULT map(),
    `properties_skipped` Array(String) DEFAULT [],
    `fm_links` Array(Tuple(kind LowCardinality(String), address String)) DEFAULT [],
    -- -1 unset, 0 false, 1 true
    `fm_auto_anchors` Int8 DEFAULT -1,
    `fm_check` Int8 DEFAULT -1,
    -- what the write answered (JSON lists)
    `anchor_warnings` String DEFAULT '[]',
    `link_warnings` String DEFAULT '[]',
    `explicit_anchors` UInt16 DEFAULT 0,
    `parsed_at` DateTime64(3) DEFAULT now64(3),
    `tombstoned_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `version` UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, source_uri)
SETTINGS index_granularity = 64, non_replicated_deduplication_window = 1000;
