-- One row per anchor a document declares: the code (a symbol, a file or a glob) a section
-- describes (docs/architecture/living-documents.md). The follow columns have the names,
-- types and meanings of loom.memory_code_links, so one engine follows both. Keyed by the
-- repository's trunk code namespace and the code's place, the reads "which anchors are on
-- these paths" are point ranges; a per-document read goes through the source_uri bloom
-- index, always bounded by code namespaces. A glob row keeps its class and key in
-- qualified_name ('#ext:.ts'); no symbol name starts with '#'. Written inside the
-- document's claim after the publish. Holds declarations and section paths, which are
-- document text: the erasure census counts every version.
-- No build before this one reads or writes the table.
CREATE TABLE IF NOT EXISTS loom.document_anchors
(
    `org` LowCardinality(String),
    -- the repository's trunk code namespace; '' unknown
    `code_namespace` LowCardinality(String),
    -- symbol and file: where it is now; glob: the literal prefix
    `path` String,
    -- symbol: its name; '' file; '*' never resolved; glob: '#<class>:<key>'
    `qualified_name` String,
    `namespace` LowCardinality(String),
    `source_uri` String,
    `anchor_key` String,
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    -- the writer of the revision that declared it
    `actor` String DEFAULT '',
    -- '' document level, '^' preamble
    `section_key` String,
    `section_path` Array(String) DEFAULT [],
    -- the section's text hash when (re)anchored
    `section_sha256` String DEFAULT '',
    `channel` Enum8('frontmatter' = 1, 'inline' = 2, 'automatic' = 3),
    -- the frontmatter key that declared it; '' for the other channels
    `declared_in` LowCardinality(String) DEFAULT '',
    `kind` Enum8('symbol' = 1, 'file' = 2, 'glob' = 3),
    -- as written: '#Invoice.total', 'src/billing/**'
    `declared` String,
    `repo_id` String DEFAULT '',
    -- 0: declared by a writer who cannot read the repository
    `resolvable` UInt8 DEFAULT 1,
    -- 'repository_unknown', 'ambiguous', 'not_found', 'not_indexed', 'no_repository_scope'
    `reason` LowCardinality(String) DEFAULT '',
    -- follows code changes (a symbol, a file with cited names)
    `tracks` UInt8 DEFAULT 0,
    -- file: the names its section cites in that file; container symbol: the section's cited names
    `cited_names` Array(String) DEFAULT [],
    -- follow columns, as loom.memory_code_links
    `body_hash` String DEFAULT '',
    `checked_hash` String DEFAULT '',
    `start_line` UInt32 DEFAULT 0,
    `end_line` UInt32 DEFAULT 0,
    `state` Enum8('fresh' = 1, 'moved' = 2, 'changed' = 3, 'missing' = 4, 'pending' = 5, 'unresolved' = 6),
    `checked_commit` String DEFAULT '',
    `checked_path` String DEFAULT '',
    `anchored_commit` String DEFAULT '',
    `anchored_path` String DEFAULT '',
    `anchored_hash` String DEFAULT '',
    `anchored_name` String DEFAULT '',
    `baseline_commit` String DEFAULT '',
    `baseline_path` String DEFAULT '',
    `baseline_name` String DEFAULT '',
    `changed_since` String DEFAULT '',
    `former` Array(Tuple(
        path String,
        name String,
        hash String,
        baseline_commit String,
        baseline_path String,
        baseline_name String)) DEFAULT [],
    `carried` UInt8 DEFAULT 0,
    `covered` UInt8 DEFAULT 0,
    `fingerprint_version` LowCardinality(String) DEFAULT '',
    `checked_at` DateTime64(3) DEFAULT now64(3),
    -- document-only: signature prints, glob classification, what a symbol is
    `sig_hash` String DEFAULT '',
    `checked_sig_hash` String DEFAULT '',
    `change_kind` Enum8('' = 0, 'signature' = 1, 'body' = 2) DEFAULT '',
    `glob_class` Enum8('' = 0, 'subtree' = 1, 'ext' = 2, 'basename' = 3, 'regex' = 4, 'all' = 5) DEFAULT '',
    `glob_key` String DEFAULT '',
    `glob_re2` String DEFAULT '',
    `glob_rank` Int32 DEFAULT 0,
    `def_kind` Enum8('' = 0, 'leaf' = 1, 'container' = 2) DEFAULT '',
    `doc_blind_hash` String DEFAULT '',
    `checked_doc_blind_hash` String DEFAULT '',
    `own_hash` String DEFAULT '',
    `checked_own_hash` String DEFAULT '',
    `pending_since` Nullable(DateTime64(3)) DEFAULT NULL,
    `mark_id` String DEFAULT '',
    `muted_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `muted_by` String DEFAULT '',
    `tombstoned_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `version` UInt64,
    INDEX idx_doc_anchors_doc source_uri TYPE bloom_filter GRANULARITY 1,
    INDEX idx_doc_anchors_former former.path TYPE bloom_filter GRANULARITY 1,
    INDEX idx_doc_anchors_anchored anchored_path TYPE bloom_filter GRANULARITY 1
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, code_namespace, path, qualified_name, namespace, source_uri, anchor_key)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;
