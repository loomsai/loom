-- code_term_df is rebuilt only after its source tables changed.
--
-- The snapshot holds one row with org = '' and namespace = '' whose term is
-- a hash of the active parts (name and row count) of code_term_freq and
-- code_doc_stats at the refresh that computed it. Every insert, merge,
-- mutation and delete gives a part a name not used before, so an equal hash
-- means neither table changed. The hash is read from part metadata (the
-- implicit min-max and count projection), not from rows.
--
-- A refresh whose hash equals the stored one writes the stored rows back as
-- they are: it reads code_term_df (about 30 bytes a row) and none of the
-- uniqExact states. Any other refresh, and the first one, merges the states
-- as before and stores its hash. The view still replaces the table whole and
-- no reader asks for org = '', so the old build's read is unchanged, and a
-- purged namespace's rows go with the refresh that follows the purge.
--
-- The branch that copies comes first: its filter takes the hash before the
-- branches after it take the source tables' parts. A part that lands in
-- between is read, and when the stored hash does not count it the next
-- refresh rebuilds once more. The other order would store a hash that counts
-- a part the rows miss, and hide that part until the next write.
--
-- REFRESH AFTER counts the hour from the end of a refresh, so a refresh
-- that outlasts an hour is followed by an hour of rest, never by the next
-- one at once. A df is as old as one hour plus one refresh at most.
ALTER TABLE loom.code_term_df_refresh MODIFY QUERY
WITH
    toString(ifNull((
        SELECT sipHash64(arraySort(groupArray((source, part, part_rows))))
        FROM
        (
            SELECT 'code_term_freq' AS source, _part AS part, count() AS part_rows
            FROM loom.code_term_freq
            GROUP BY _part
            UNION ALL
            SELECT 'code_doc_stats' AS source, _part AS part, count() AS part_rows
            FROM loom.code_doc_stats
            GROUP BY _part
        )
    ), 0)) AS parts_now,
    ifNull((
        SELECT term
        FROM loom.code_term_df
        WHERE org = '' AND namespace = ''
        LIMIT 1
    ), '') AS parts_then
SELECT
    org,
    namespace,
    term,
    df,
    avgdl,
    refreshed_at
FROM loom.code_term_df
WHERE parts_now = parts_then
UNION ALL
SELECT
    toLowCardinality('') AS org,
    toLowCardinality('') AS namespace,
    parts_now AS term,
    toUInt32(0) AS df,
    toFloat32(0) AS avgdl,
    now() AS refreshed_at
WHERE parts_now != parts_then
UNION ALL
SELECT
    org,
    namespace,
    term,
    toUInt32(uniqExactMerge(df_state)) AS df,
    toFloat32(0) AS avgdl,
    now() AS refreshed_at
FROM loom.code_term_freq
WHERE term != '' AND parts_now != parts_then
GROUP BY
    org,
    namespace,
    term
UNION ALL
SELECT
    org,
    namespace,
    '' AS term,
    toUInt32(count()) AS df,
    toFloat32(avgOrDefault(token_count)) AS avgdl,
    now() AS refreshed_at
FROM loom.code_doc_stats FINAL
WHERE parts_now != parts_then
GROUP BY
    org,
    namespace
SETTINGS optimize_aggregation_in_order = 1;

ALTER TABLE loom.code_term_df_refresh MODIFY REFRESH AFTER 1 HOUR;
