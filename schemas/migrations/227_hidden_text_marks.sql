-- Hidden text an extractor marked in an original (docs/architecture/living-documents.md,
-- "Hidden text"; docs/reference/extractor-contract.md).
--
-- loom.chunks.hidden_reason: why the original hid the chunk's text ('' for none); one of
--   hidden_text.REASONS. hidden_slide and hidden_sheet label a chunk and never hide it.
-- loom.chunks.hidden_passage: the passage hash (hidden_text.passage_sha256) of the hidden
--   passage the chunk was cut from; '' for none.
-- loom.chunks.hidden: 1 when default reads leave the chunk out (a detected reason).
--   Written by every chunk writer; a build that predates it writes 0.
-- loom.documents.hidden_checked: 1 when this revision's extraction checked for hidden text.
-- loom.documents.hidden_json: the hidden passages' spans over `content`
--   ('' not checked, '[]' checked and none; hidden_text.spans_json).
-- loom.chunk_terms.hidden: the chunk's `hidden`, which loom.chunk_terms_mv writes on
--   each of its postings, so a default ranking reads none of a hidden chunk's
--   (chunk_terms._candidates). A posting stored before this file is of a chunk that
--   predates the column: 0.
ALTER TABLE loom.chunks
    ADD COLUMN IF NOT EXISTS `hidden_reason` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `hidden_passage` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `hidden` UInt8 DEFAULT 0;

ALTER TABLE loom.documents
    ADD COLUMN IF NOT EXISTS `hidden_checked` UInt8 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `hidden_json` String DEFAULT '';

ALTER TABLE loom.chunk_terms
    ADD COLUMN IF NOT EXISTS `hidden` UInt8 DEFAULT 0;

-- The view's select is chunk_terms.VIEW_SELECT_SQL (tests/unit/test_chunk_terms_view.py).
ALTER TABLE loom.chunk_terms_mv MODIFY QUERY
SELECT
    org,
    namespace,
    posting.1 AS term,
    sipHash64(namespace, of_source_uri, of_doc_version) AS version_id,
    chunk_idx,
    posting.2 AS term_count,
    doc_len,
    shared,
    hidden,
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
        hidden,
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
