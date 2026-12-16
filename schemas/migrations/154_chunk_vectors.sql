-- The index table for document vectors (docs/architecture/clickhouse.md).
--
-- loom.chunk_vectors holds one row per chunk of a namespace whose document search
-- uses an HNSW index: the chunk's key, its three identity columns and its vector.
-- It is derived from loom.chunks. No statement inserts into it and no search reads
-- it, so the table is empty, and a build that predates it never names it.
--
-- One partition per (org, namespace, embedding_model): a filter on a partition-key
-- column prunes parts before the index is searched, while a filter on a sort-key
-- column that removes a row of a part makes ClickHouse scan the part instead. So
-- every column a candidate read filters on is in the partition key, and an erasure
-- drops whole partitions.
--
-- The index's dimension and quantization are written here for a 3,072-wide vector.
-- The runner renders them for the width this deployment stores when it applies the
-- statement (server/core/schema/vector_index_ddl.py); this file stays as it is.
--
-- CODEC(NONE) stores the vectors uncompressed, so a read of them decompresses
-- nothing. index_granularity is 16 because ClickHouse schedules the read of a
-- candidate row by its granule, and 8,192 rows of 3,072-wide vectors are 50 MB.
CREATE TABLE IF NOT EXISTS loom.chunk_vectors
(
    `org`             LowCardinality(String),
    `namespace`       LowCardinality(String),
    `embedding_model` LowCardinality(String),
    `source_uri`      String,
    `chunk_idx`       UInt32,
    `doc_version`     UInt64,
    `agent`           LowCardinality(String) DEFAULT '-',
    `user_id`         String DEFAULT '-',
    `session_id`      String DEFAULT '-',
    `embedding`       Array(BFloat16) CODEC(NONE),
    INDEX embedding_hnsw embedding
        TYPE vector_similarity('hnsw', 'cosineDistance', 3072, 'b1', 32, 128)
        GRANULARITY 100000000
)
ENGINE = MergeTree
PARTITION BY (org, namespace, embedding_model)
ORDER BY (org, namespace, embedding_model, source_uri, chunk_idx, doc_version)
SETTINGS index_granularity = 16, non_replicated_deduplication_window = 1000;
