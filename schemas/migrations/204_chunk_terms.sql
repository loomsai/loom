-- The postings of loom.chunks: each chunk's term counts and length, one row a term
-- (docs/architecture/clickhouse.md, "Postings").
--
-- loom.chunk_terms holds, for a chunk, one term row per distinct word of 3 to 128 bytes
-- of its context and text, and one chunk row (`term = ''`) that carries the chunk's
-- address, version and writer. A ranking reads the rows of its own terms; the chunk
-- row maps an id back to the chunk's key, lets a user erasure find a user's postings,
-- and says that the chunk's postings exist.
--
-- `version_id` is sipHash64(namespace, source_uri, doc_version): the key holds it in
-- place of the address, with no embedding model, so a chunk written again under another
-- model replaces its rows. `term_count` and `doc_len` are not named `tf` and `dl`: the
-- score's lambdas bind those names. No TTL: a posting leaves when its chunk does.
--
-- The view writes the rows inside the chunk's insert, so a build that predates the
-- table writes them too. The inner select computes each chunk's (term, count) pairs
-- once and reads the address, version and writer under other names, so the outer
-- aliases of the same names do not replace them inside the id. The chunk row is the
-- last pair. A word's count is its ordinal at its last occurrence, so no array is
-- longer than the chunk's words. Rows stored before this file have no postings.
--
-- index_granularity 1024 is the smallest of 256, 1,024 and 8,192 whose ranking
-- aggregate costs within a tenth of the cheapest a matched row, over one merged part
-- and 47 unmerged ones; it cannot be altered after the CREATE.
CREATE TABLE IF NOT EXISTS loom.chunk_terms
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    -- '' on the chunk row
    `term` String,
    `version_id` UInt64,
    `chunk_idx` UInt32,
    -- 0 on the chunk row
    `term_count` UInt32,
    -- the chunk's words, of any length
    `doc_len` UInt32,
    -- 1 when the chunk's user_id is '-'
    `shared` UInt8,
    -- the three below are set on the chunk row only
    `source_uri` String DEFAULT '',
    `doc_version` UInt64 DEFAULT 0,
    `user_id` String DEFAULT ''
)
ENGINE = ReplacingMergeTree
PARTITION BY cityHash64(org, namespace) % 16
ORDER BY (org, namespace, term, version_id, chunk_idx)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;

CREATE MATERIALIZED VIEW IF NOT EXISTS loom.chunk_terms_mv TO loom.chunk_terms AS
SELECT
    org,
    namespace,
    posting.1 AS term,
    sipHash64(namespace, of_source_uri, of_doc_version) AS version_id,
    chunk_idx,
    posting.2 AS term_count,
    doc_len,
    shared,
    if(term = '', of_source_uri, '') AS source_uri,
    if(term = '', of_doc_version, 0) AS doc_version,
    if(term = '', of_user_id, '') AS user_id
FROM
(
    WITH arrayConcat(splitByNonAlpha(lowerUTF8(context)), splitByNonAlpha(lowerUTF8(content))) AS words
    SELECT
        org,
        namespace,
        chunk_idx,
        source_uri AS of_source_uri,
        doc_version AS of_doc_version,
        user_id AS of_user_id,
        toUInt32(length(words)) AS doc_len,
        toUInt8(user_id = '-') AS shared,
        arrayPushBack(
            arrayMap(
                w -> (w.1, toUInt32(w.2)),
                arrayFilter(
                    w -> w.3 = 1 AND length(w.1) BETWEEN 3 AND 128,
                    arrayZip(
                        words,
                        arrayEnumerateUniq(words),
                        arrayReverse(arrayEnumerateUniq(arrayReverse(words)))
                    )
                )
            ),
            ('', toUInt32(0))
        ) AS postings
    FROM loom.chunks
    WHERE content != '' AND embedding_dim > 0 AND doc_superseded_at IS NULL
        AND NOT match(namespace, '^acl-[0-9a-f]{24}$')
)
ARRAY JOIN postings AS posting;

-- The id of each retired version, so a statement on the postings excludes them by id.
-- MATERIALIZED: no writer names it, so a build that predates it inserts as before. The
-- table holds one narrow row a retired version, so the rows stored before this file are
-- rewritten here.
ALTER TABLE loom.chunk_supersessions
    ADD COLUMN IF NOT EXISTS `version_id` UInt64
    MATERIALIZED sipHash64(namespace, source_uri, doc_version);

ALTER TABLE loom.chunk_supersessions MATERIALIZE COLUMN version_id;
