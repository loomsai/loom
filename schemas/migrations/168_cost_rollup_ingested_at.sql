-- The cost rollup resumes from when ClickHouse took each ledger row
-- (`ingested_at`), as loom_telemetry.sli_minute does (045), not from its `ts`:
-- a row whose insert committed after the old `ts` mark had passed it was
-- counted by neither the rollup nor cost.summary's live tail.
--
-- The table is partitioned by month and a partition key cannot be altered, so a
-- refresh that writes two months writes two parts, which commit one at a time.
-- Each month's part therefore carries its own mark: a sentinel row with org,
-- namespace, agent and operation '', day = the first of the month, every state
-- empty and `ingested_hwm` = where that month's fold stopped. It sorts into its
-- month's partition, so it commits with the rows it vouches for.
--
-- The runner applies the INSERT and the MODIFY QUERY below through
-- server/core/schema/view_cutover.py: it stops the view on every replica, waits
-- until no replica runs a refresh, runs them unless MODIFY QUERY already ran,
-- and starts the view again. The sentinels carry T, the old view's
-- max(ts_hwm), and ingested_hwm 0: the new query folds only rows with ts > T,
-- which the old one never folded, so no row is counted twice.
-- loom: view-cutover loom.agent_cost_rollup_refresh
ALTER TABLE loom.agent_cost_rollup_daily
    ADD COLUMN IF NOT EXISTS `ingested_hwm` SimpleAggregateFunction(max, DateTime64(3))
        DEFAULT toDateTime64(0, 3);

INSERT INTO loom.agent_cost_rollup_daily (org, namespace, agent, day, operation, ts_hwm, ingested_hwm)
SELECT '', '', '', month, '', (SELECT max(ts_hwm) FROM loom.agent_cost_rollup_daily),
    toDateTime64(0, 3)
FROM (SELECT arrayJoin([toStartOfMonth(now('UTC')) - toIntervalMonth(1),
                        toStartOfMonth(now('UTC'))]) AS month);

-- Folds the ledger in once a minute, each row once, by `ingested_at`, into the
-- day of its `ts` (UTC).
--  * Two months are folded, the previous and the current one by `ts`, each from
--    its own mark. A month with no mark yet reads from 0. Rows with a `ts` before
--    the previous month, or past the current one, are left out;
--    `loom.cost.rollup_missed_rows` counts the late ones.
--  * `since` is T, carried forward on every sentinel: rows with a `ts` at or
--    before it were folded by the old query.
--  * `fold_to` is sli_minute's: at most an hour past the first row not folded,
--    never later than 70 s ago, which leaves a ledger insert that long to
--    commit. A month's sentinel is written only when `fold_to` passes its mark.
--  * Data rows keep `ts_hwm` = max(ts) of the refresh, which an older build's
--    live tail reads, capped at now: a row stamped by a clock running ahead
--    would otherwise hide every org's events up to its `ts` from that tail.
--  * Rows with an empty org are left out: no caller reads them, and the sentinel
--    is the only row with org ''.
ALTER TABLE loom.agent_cost_rollup_refresh MODIFY QUERY
WITH
    toStartOfMonth(now('UTC')) AS this_month,
    this_month - toIntervalMonth(1) AS last_month,
    ifNull((SELECT max(ingested_hwm) FROM loom.agent_cost_rollup_daily
            WHERE org = '' AND namespace = '' AND agent = '' AND day = last_month
              AND operation = ''), toDateTime64(0, 3)) AS last_mark,
    ifNull((SELECT max(ingested_hwm) FROM loom.agent_cost_rollup_daily
            WHERE org = '' AND namespace = '' AND agent = '' AND day = this_month
              AND operation = ''), toDateTime64(0, 3)) AS this_mark,
    ifNull((SELECT max(ts_hwm) FROM loom.agent_cost_rollup_daily
            WHERE org = '' AND namespace = '' AND agent = '' AND day >= last_month
              AND operation = ''), toDateTime64(0, 3)) AS since,
    toDateTime64(last_month, 3, 'UTC') AS last_start,
    toDateTime64(this_month, 3, 'UTC') AS this_start,
    toDateTime64(this_month + toIntervalMonth(1), 3, 'UTC') AS next_start,
    ifNull((SELECT min(ingested_at)
            FROM (SELECT ts, org, ingested_at FROM loom.agent_events
                  UNION ALL SELECT ts, org, ingested_at FROM loom.agent_events_private)
            WHERE org != '' AND ts > since
              AND ((ts >= last_start AND ts < this_start AND ingested_at > last_mark)
                OR (ts >= this_start AND ts < next_start AND ingested_at > this_mark))),
           toDateTime64(0, 3)) AS first_unfolded,
    least(if(first_unfolded > toDateTime64(0, 3), first_unfolded + toIntervalHour(1), now64(3)),
          now64(3) - toIntervalSecond(70)) AS fold_to
SELECT
    org,
    namespace,
    agent,
    toDate(ts, 'UTC') AS day,
    operation,
    sumStateIf(upstream_cost_usd, mirror_marked = 0) AS cost_usd_state,
    sumStateIf(toUInt64(input_tokens) + toUInt64(output_tokens), mirror_marked = 0) AS tokens_state,
    sumStateIf(toUInt64(embedding_tokens), mirror_marked = 0) AS embed_tokens_state,
    countStateIf(mirror_marked = 0) AS ops_state,
    sumStateIf(toUInt64(1), mirror_marked = 0 AND success = false) AS errors_state,
    sumStateIf(toUInt64(latency_ms), mirror_marked = 0) AS latency_sum_state,
    quantilesStateIf(0.5, 0.95, 0.99)(latency_ms, mirror_marked = 0) AS latency_quantile_state,
    sumStateIf(upstream_cost_usd, mirror_marked != 0) AS marked_cost_usd_state,
    sumStateIf(toUInt64(input_tokens) + toUInt64(output_tokens), mirror_marked != 0) AS marked_tokens_state,
    sumStateIf(toUInt64(embedding_tokens), mirror_marked != 0) AS marked_embed_tokens_state,
    countStateIf(mirror_marked != 0) AS marked_ops_state,
    least(max(ts), now64(3)) AS ts_hwm,
    toDateTime64(0, 3) AS ingested_hwm
FROM (SELECT ts, org, namespace, agent, operation, latency_ms, input_tokens, output_tokens,
             embedding_tokens, upstream_cost_usd, success, mirror_marked, ingested_at
      FROM loom.agent_events
      UNION ALL
      SELECT ts, org, namespace, agent, operation, latency_ms, input_tokens, output_tokens,
             embedding_tokens, upstream_cost_usd, success, mirror_marked, ingested_at
      FROM loom.agent_events_private)
WHERE org != '' AND ts > since AND ingested_at <= fold_to
  AND ((ts >= last_start AND ts < this_start AND ingested_at > last_mark)
    OR (ts >= this_start AND ts < next_start AND ingested_at > this_mark))
GROUP BY org, namespace, agent, day, operation
UNION ALL
SELECT
    '' AS org,
    '' AS namespace,
    '' AS agent,
    month AS day,
    '' AS operation,
    sumStateIf(toDecimal64(0, 6), false) AS cost_usd_state,
    sumStateIf(toUInt64(0), false) AS tokens_state,
    sumStateIf(toUInt64(0), false) AS embed_tokens_state,
    countStateIf(false) AS ops_state,
    sumStateIf(toUInt64(0), false) AS errors_state,
    sumStateIf(toUInt64(0), false) AS latency_sum_state,
    quantilesStateIf(0.5, 0.95, 0.99)(toUInt32(0), false) AS latency_quantile_state,
    sumStateIf(toDecimal64(0, 6), false) AS marked_cost_usd_state,
    sumStateIf(toUInt64(0), false) AS marked_tokens_state,
    sumStateIf(toUInt64(0), false) AS marked_embed_tokens_state,
    countStateIf(false) AS marked_ops_state,
    since AS ts_hwm,
    fold_to AS ingested_hwm
FROM (SELECT arrayJoin([last_month, this_month]) AS month)
WHERE fold_to > if(month = this_month, this_mark, last_mark)
GROUP BY month
-- The refresh's INSERT runs with these settings: one insert stream, squashed
-- into one block of up to 2^32 rows (the server caps the setting there), so
-- each month gets one part: its sentinel and the rows it vouches for commit
-- together.
SETTINGS max_insert_threads = 1, min_insert_block_size_rows = 1000000000000,
    min_insert_block_size_bytes = 0;
