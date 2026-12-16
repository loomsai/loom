-- The session word statistics of the turns written before session_term_freq's views
-- existed: each statement is its view's SELECT over the whole table.
--  * A rerun (the runner re-runs every statement of a file that did not finish) adds the
--    same keys to the same states, so df and N do not move; rows and dl_sum double
--    together, so avgdl does not move. A turn inserted between the views' creation and this
--    statement is counted by both, the same way.
--  * max_execution_time stays under the runner's shortest read timeout (300 s), so
--    ClickHouse cancels a statement the runner gave up on instead of leaving it running
--    under the next attempt.
--  * A frequent term's state is a 3 KiB sketch, and the statement holds one for each
--    (namespace, month, term): four threads, a GROUP BY that spills past 256 MiB and
--    blocks of 8,192 rows keep it in a few hundred MiB. With the defaults, 200,000 turns
--    of about 800 characters ran a 3 GiB server out of memory.
--  * A deployment too large for that is refused before this file by the
--    session_term_backfill precheck (server/core/schema/prechecks.py), which names
--    `loom lexical-stats-rebuild --backfill`. That command ends by writing the marker row
--    read below; the statements then read nothing and the file is recorded.
INSERT INTO loom.session_term_freq (org, namespace, corpus, term_hash, month, df_state, rows, dl_sum)
SELECT org, namespace, 'conversation', term_hash, month, uniqCombined64State(12)(k),
       toUInt64(countIf(term_hash = 0)), toUInt64(sumIf(dl, term_hash = 0))
FROM
(
    SELECT org, namespace, toYYYYMM(ts) AS month,
           (thread_id, msg_id, toString(cityHash64(content))) AS k,
           splitByNonAlpha(lowerUTF8(content)) AS toks,
           length(arrayFilter(t -> length(t) >= 3, toks)) AS dl,
           arrayPushFront(arrayMap(t -> cityHash64(t),
               arrayDistinct(arrayFilter(t -> length(t) >= 3, toks))), toUInt64(0)) AS hashes
    FROM loom.conversations
    WHERE role IN ('user', 'assistant') AND content != '' AND tombstoned_at IS NULL
      AND (SELECT count() FROM loom.session_term_freq
           WHERE org = '' AND namespace = '' AND corpus = 'backfilled') = 0
)
ARRAY JOIN hashes AS term_hash
GROUP BY org, namespace, month, term_hash
SETTINGS max_execution_time = 240, max_threads = 4,
         max_bytes_before_external_group_by = 268435456, max_block_size = 8192,
         min_insert_block_size_rows = 8192, min_insert_block_size_bytes = 0;

INSERT INTO loom.session_term_freq (org, namespace, corpus, term_hash, month, df_state, rows, dl_sum)
SELECT org, namespace, 'evidence', term_hash, month, uniqCombined64State(12)(k),
       toUInt64(countIf(term_hash = 0)), toUInt64(sumIf(dl, term_hash = 0))
FROM
(
    SELECT org, namespace, toYYYYMM(observed_at) AS month,
           (session_id, toString(role), toString(content_sha256)) AS k,
           splitByNonAlpha(lowerUTF8(content)) AS toks,
           length(arrayFilter(t -> length(t) >= 3, toks)) AS dl,
           arrayPushFront(arrayMap(t -> cityHash64(t),
               arrayDistinct(arrayFilter(t -> length(t) >= 3, toks))), toUInt64(0)) AS hashes
    FROM loom.memory_evidence
    WHERE role IN ('user', 'assistant') AND source_type = 'message' AND content != ''
      AND tombstoned_at IS NULL
      AND (SELECT count() FROM loom.session_term_freq
           WHERE org = '' AND namespace = '' AND corpus = 'backfilled') = 0
)
ARRAY JOIN hashes AS term_hash
GROUP BY org, namespace, month, term_hash
SETTINGS max_execution_time = 240, max_threads = 4,
         max_bytes_before_external_group_by = 268435456, max_block_size = 8192,
         min_insert_block_size_rows = 8192, min_insert_block_size_bytes = 0;
