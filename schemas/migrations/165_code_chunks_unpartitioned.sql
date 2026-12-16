-- loom.code_chunks has no partition key.
--
-- A partition per (org, namespace) gave every repository index parts of its
-- own that never merge with another's: at thousands of indexed namespaces the
-- table holds at least as many parts, each erasure mutation walks all of
-- them, and one insert block may span at most 100 namespaces
-- (`max_partitions_per_insert_block`). Without it, parts merge across
-- tenants; a read or a purge of one namespace still selects its rows by the
-- sort key, which leads with (org, namespace). Columns, indexes and the sort
-- key are unchanged.
--
-- A partition key is CREATE-only, so the table is rebuilt, not altered. On a
-- database whose code_chunks holds rows, run scripts/ops/table_rebuild.py
-- --table code_chunks before deploying this file; the runner then finds the
-- target layout and records the file. On chDB (Loom Lite) the boot copies the
-- rows itself.
--
-- loom: rebuild-if-empty code_chunks

CREATE TABLE loom.code_chunks
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `embedding_model` LowCardinality(String),
    `path` String,
    `chunk_id` UUID,
    `scope` String DEFAULT '',
    `kind` Enum8('function' = 1, 'class_skeleton' = 2, 'comment_block' = 3, 'file_header' = 4, 'other' = 5) DEFAULT 'other',
    `start_line` UInt32 DEFAULT 0,
    `end_line` UInt32 DEFAULT 0,
    `content` String CODEC(ZSTD(1)),
    `content_hash` FixedString(64) DEFAULT '',
    `context_text` String DEFAULT '',
    `context_description` String DEFAULT '',
    `context_source` Enum8('structural' = 1, 'llm' = 2) DEFAULT 'structural',
    `lexemes` String DEFAULT '',
    `symbol_ids` Array(String) DEFAULT [],
    `embedding` Array(BFloat16) DEFAULT [] CODEC(NONE),
    `embedding_dim` UInt16 DEFAULT 0,
    `embed_attempts` UInt16 DEFAULT 0,
    `embed_last_error` String DEFAULT '',
    `embed_failed_at` Nullable(DateTime) DEFAULT NULL,
    `indexed_commit` FixedString(40) DEFAULT '',
    `tombstoned_at` Nullable(DateTime) DEFAULT NULL,
    `created_at` DateTime DEFAULT now(),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    INDEX idx_code_chunks_hash content_hash TYPE bloom_filter GRANULARITY 4,
    INDEX idx_code_chunks_symbols symbol_ids TYPE bloom_filter(0.01) GRANULARITY 4,
    INDEX idx_code_chunks_content_ng lower(content) TYPE text(tokenizer = ngrams(3)) GRANULARITY 100000000,
    INDEX idx_code_chunks_lexemes lexemes TYPE text(tokenizer = splitByNonAlpha) GRANULARITY 100000000
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, embedding_model, path, chunk_id)
SETTINGS index_granularity = 256, min_bytes_for_wide_part = 134217728, non_replicated_deduplication_window = 1000;
