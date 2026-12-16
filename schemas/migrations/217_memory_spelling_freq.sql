-- memory.search's spelling lookup (server/memory/store/query_spellings.py): how many
-- served rows of a namespace write each spelling of a word, read by key.
--
-- One row per (org, namespace, lowercase word, spelling as written), holding a
-- uniqCombined(14) state over the identities of the rows that write it. A state, not
-- a count: every version of a key re-inserts its embedding row with the same text,
-- and the late-row fold can read a row a pass already folded; a state counts the key
-- once either way. No partition key, so a word is one granule per part, and a
-- granule of 32 rows decodes few neighbouring states.
CREATE TABLE IF NOT EXISTS loom.memory_spelling_freq
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `word` String,
    `spelling` String,
    `rows_state` AggregateFunction(uniqCombined(14), Tuple(String, String, String, String, String)),
    `ts_hwm` SimpleAggregateFunction(max, UInt64) DEFAULT 0
)
ENGINE = AggregatingMergeTree
ORDER BY (org, namespace, word, spelling)
SETTINGS index_granularity = 32, non_replicated_deduplication_window = 1000;

-- Folds memory_embeddings by version as memory_term_freq_refresh does: each pass takes
-- the rows above the sentinel row's high-water mark (org = '' never matches a read)
-- and at least 10 s old. A word is a whole alphabetic word of four or more letters
-- (MIN_WORD_LEN and WORD_PATTERN in server/memory/domain/query_spelling.py). The
-- status and type lists are the default read set's (SERVED_STATUSES,
-- excluded_from_unfiltered_search); tests/unit/test_memory_spelling_freq.py holds them
-- to the Python constants. The first pass folds every row already in the table.
CREATE MATERIALIZED VIEW IF NOT EXISTS loom.memory_spelling_freq_refresh
REFRESH EVERY 1 MINUTE APPEND TO loom.memory_spelling_freq
DEFINER = CURRENT_USER SQL SECURITY DEFINER
AS SELECT
    org,
    namespace,
    lower(spelling) AS word,
    spelling,
    uniqCombinedState(14)((toString(agent), user_id, session_id, toString(scope), memory_key)) AS rows_state,
    max(version) AS ts_hwm
FROM loom.memory_embeddings
ARRAY JOIN arrayDistinct(extractAll(content_excerpt, '\\b[A-Za-z]{4,}\\b')) AS spelling
WHERE embedding_dim > 0 AND tombstoned_at IS NULL
  AND status IN ('active', 'conflicted')
  AND memory_type NOT IN ('episodic', 'profile', 'reflection')
  AND version > (
      SELECT max(ts_hwm) FROM loom.memory_spelling_freq
      WHERE org = '' AND namespace = '' AND word = '' AND spelling = '')
  AND version <= toUInt64(toUnixTimestamp64Nano(now64(9) - toIntervalSecond(10)))
GROUP BY org, namespace, word, spelling
UNION ALL
SELECT
    '' AS org,
    '' AS namespace,
    '' AS word,
    '' AS spelling,
    uniqCombinedStateIf(14)((toString(agent), user_id, session_id, toString(scope), memory_key), 0) AS rows_state,
    max(version) AS ts_hwm
FROM loom.memory_embeddings
WHERE version > (
      SELECT max(ts_hwm) FROM loom.memory_spelling_freq
      WHERE org = '' AND namespace = '' AND word = '' AND spelling = '')
  AND version <= toUInt64(toUnixTimestamp64Nano(now64(9) - toIntervalSecond(10)))
HAVING max(version) > 0;

-- The word columns and text indexes migration 185 added for the capped reads this
-- roll-up replaces. No release carries 185, so no serving build reads them.
ALTER TABLE loom.memory_embeddings
    DROP INDEX IF EXISTS content_excerpt_cased_text,
    DROP INDEX IF EXISTS content_excerpt_plain_text;
ALTER TABLE loom.memory_embeddings
    DROP COLUMN IF EXISTS content_excerpt_cased,
    DROP COLUMN IF EXISTS content_excerpt_plain;
