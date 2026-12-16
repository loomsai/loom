-- Session search's lexical leg: a text index that narrows each statement to the granules
-- holding a query term, and the per-namespace document frequencies
-- (server/knowledge/store/session_lexical.py, server/knowledge/app/bm25.py).
--
-- The indexes are metadata only: inserts and merges build them into every new part. Parts
-- written before this file are built out of band with scripts/ops/materialize_partitions.py,
-- a partition at a time, never at boot (docs/operations/upgrades.md); until then the leg
-- reads them by scan. The conversations index is on the expression lowerUTF8(content), so
-- every statement spells its predicate hasAnyTokens(lowerUTF8(content), ...) to use it.
ALTER TABLE loom.conversations
    ADD INDEX IF NOT EXISTS content_text lowerUTF8(content)
        TYPE text(tokenizer = splitByNonAlpha) GRANULARITY 100000000;
ALTER TABLE loom.memory_evidence
    ADD INDEX IF NOT EXISTS content_lc_text content_lc
        TYPE text(tokenizer = splitByNonAlpha) GRANULARITY 100000000;

-- Per (namespace, corpus, month) document frequency of each term over live user and
-- assistant turns, and, on the row whose term_hash is 0, the corpus size and summed length.
--  * term_hash = cityHash64(term). The table holds no words, so a deleted session or a turn
--    past retention leaves no text behind here. A 64-bit collision merges two terms' counts,
--    at a negligible rate.
--  * month = toYYYYMM of the turn's time (ts; observed_at for evidence). A read sums only the
--    months inside the namespace's retention window, so turns the retention removed stop
--    counting a month at a time.
--  * df_state counts distinct served turns: a conversation turn is (thread_id, msg_id,
--    cityHash64(content)), the collapse every reader applies across agents (TURN in
--    server/knowledge/store/conversations.py); an evidence turn is (session_id, role,
--    content_sha256). A replayed window, a turn two agents logged and a re-run of the
--    backfill therefore count once.
--  * uniqCombined64(12): deterministic, exact while small, then a fixed 3 KiB HLL state
--    (relative error about 1.6%, which moves an IDF by about 0.016). A namespace of
--    billions of turns keeps each term's state at that bound, where uniqExact would hold
--    every key.
--  * rows / dl_sum: summed per insert, read only as dl_sum / rows (avgdl), which a
--    duplicated insert leaves unchanged.
--  * Deletes are not subtracted (the views see inserts only); `loom lexical-stats-rebuild
--    --org <org> --namespace <ns>` rebuilds a namespace from its live rows.
--  * Rows with corpus 'backfilled' mark the backfill's progress (the session_term_backfill
--    migration, `loom lexical-stats-rebuild --backfill`); no statistics read names that
--    corpus.
CREATE TABLE IF NOT EXISTS loom.session_term_freq
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `corpus` LowCardinality(String),
    `term_hash` UInt64,
    `month` UInt32,
    `df_state` AggregateFunction(uniqCombined64(12), Tuple(String, String, String)),
    `rows` SimpleAggregateFunction(sum, UInt64),
    `dl_sum` SimpleAggregateFunction(sum, UInt64)
)
ENGINE = AggregatingMergeTree
ORDER BY (org, namespace, corpus, term_hash, month)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;

-- Each turn is split once, in the subquery, for both its length and its distinct terms of
-- 3 or more bytes (server.core.bm25.MIN_TERM_LEN); term 0 is the corpus row. The view reads
-- `content`, never `content_lc`, so it does not depend on whether an insert block carries
-- MATERIALIZED columns.
CREATE MATERIALIZED VIEW IF NOT EXISTS loom.conversation_term_freq_mv TO loom.session_term_freq
AS SELECT
    org,
    namespace,
    'conversation' AS corpus,
    term_hash,
    month,
    uniqCombined64State(12)(k) AS df_state,
    toUInt64(countIf(term_hash = 0)) AS rows,
    toUInt64(sumIf(dl, term_hash = 0)) AS dl_sum
FROM
(
    SELECT
        org,
        namespace,
        toYYYYMM(ts) AS month,
        (thread_id, msg_id, toString(cityHash64(content))) AS k,
        splitByNonAlpha(lowerUTF8(content)) AS toks,
        length(arrayFilter(t -> length(t) >= 3, toks)) AS dl,
        arrayPushFront(arrayMap(t -> cityHash64(t),
            arrayDistinct(arrayFilter(t -> length(t) >= 3, toks))), toUInt64(0)) AS hashes
    FROM loom.conversations
    WHERE role IN ('user', 'assistant') AND content != '' AND tombstoned_at IS NULL
)
ARRAY JOIN hashes AS term_hash
GROUP BY org, namespace, month, term_hash;

CREATE MATERIALIZED VIEW IF NOT EXISTS loom.evidence_term_freq_mv TO loom.session_term_freq
AS SELECT
    org,
    namespace,
    'evidence' AS corpus,
    term_hash,
    month,
    uniqCombined64State(12)(k) AS df_state,
    toUInt64(countIf(term_hash = 0)) AS rows,
    toUInt64(sumIf(dl, term_hash = 0)) AS dl_sum
FROM
(
    SELECT
        org,
        namespace,
        toYYYYMM(observed_at) AS month,
        (session_id, toString(role), toString(content_sha256)) AS k,
        splitByNonAlpha(lowerUTF8(content)) AS toks,
        length(arrayFilter(t -> length(t) >= 3, toks)) AS dl,
        arrayPushFront(arrayMap(t -> cityHash64(t),
            arrayDistinct(arrayFilter(t -> length(t) >= 3, toks))), toUInt64(0)) AS hashes
    FROM loom.memory_evidence
    WHERE role IN ('user', 'assistant') AND source_type = 'message' AND content != ''
      AND tombstoned_at IS NULL
)
ARRAY JOIN hashes AS term_hash
GROUP BY org, namespace, month, term_hash;
