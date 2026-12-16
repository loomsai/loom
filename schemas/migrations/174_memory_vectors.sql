-- The index table for memory search vectors, and the state of each namespace's index
-- (docs/architecture/clickhouse.md, "The memory vector index").
--
-- loom.memory_vectors holds a copy of the vector of each loom.memory_embeddings row
-- version of a namespace whose memory search uses an HNSW index: the row's identity,
-- scope, model, key and version, its created_at and retention stamps, which the
-- retention TTL reads as it reads the source's, and its vector. It holds only rows that
-- are servable as written (no tombstone, a default served status, a type an unfiltered
-- search reads) of the model and width the namespace's build names. No statement
-- inserts into it while memory_vector_index_max_namespaces_per_org is 0, the default,
-- and no search reads it.
--
-- One partition per (org, namespace, embedding_model, scope): a filter on a
-- partition-key column prunes parts before the graph is searched, while a filter on a
-- sort-key column makes ClickHouse scan the part. A namespace-wide private read and a
-- shared read are different read sets, so scope is in the partition key. An erasure
-- drops whole partitions.
--
-- The index's dimension and quantization are written here for a 3,072-wide vector, as
-- for loom.chunk_vectors; the runner renders them for the width this deployment stores
-- (server/core/schema/vector_index_ddl.py), and this file stays as it is.
CREATE TABLE IF NOT EXISTS loom.memory_vectors
(
    `org`             LowCardinality(String),
    `namespace`       LowCardinality(String),
    `agent`           LowCardinality(String),
    `user_id`         String,
    `session_id`      String,
    `scope`           Enum8('private' = 1, 'shared' = 2),
    `embedding_model` LowCardinality(String),
    `memory_key`      String,
    `version`         UInt64,
    `created_at`      DateTime,
    `embedding`       Array(BFloat16) CODEC(NONE),
    `retention_days`     UInt16 DEFAULT 0,
    `org_retention_days` UInt16 DEFAULT 0,
    `warm_days`          UInt16 DEFAULT 0,
    INDEX embedding_hnsw embedding
        TYPE vector_similarity('hnsw', 'cosineDistance', 3072, 'b1', 32, 128)
        GRANULARITY 100000000
)
ENGINE = MergeTree
PARTITION BY (org, namespace, embedding_model, scope)
ORDER BY (org, namespace, embedding_model, scope, agent, user_id, session_id, memory_key, version)
SETTINGS index_granularity = 16, non_replicated_deduplication_window = 1000;

-- The state of a namespace's memory vector index, in loom.chunk_vector_state's shape.
-- Its slots: method (brute_force or hnsw, written by the index worker's selection),
-- reset, build, purge (a redaction or a refusal cleanup deleted vectors whose copies
-- the next audit drops with a rebuild) and size (the rows the namespace's exact scans
-- read, as the selection last counted them). The rows hold namespace names, counters
-- and a cursor that is a copy of a memory key: no memory text and no vector. A
-- namespace erasure deletes them.
CREATE TABLE IF NOT EXISTS loom.memory_vector_state
(
    `org`        LowCardinality(String),
    `namespace`  String,
    `slot`       LowCardinality(String),
    `value`      String DEFAULT '',
    `detail`     String DEFAULT '{}',
    `actor`      String DEFAULT '',
    `written_at` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(written_at)
ORDER BY (org, namespace, slot)
SETTINGS index_granularity = 64, non_replicated_deduplication_window = 1000;
