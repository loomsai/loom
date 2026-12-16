-- Paid spend per hour for the cost-cap guards (server/observability/budget.py): scope 'n'
-- per namespace and operation, 'u' per named user, 'w' the refresh's mark. Layout, window
-- and erasure: docs/architecture/cost-budgets.md, "The spend read".
CREATE TABLE IF NOT EXISTS loom.agent_spend_hourly
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `scope` LowCardinality(String),
    `user_id` String,
    `operation` LowCardinality(String),
    `hour` DateTime,
    `cost_usd` SimpleAggregateFunction(sum, Decimal(38, 6)),
    `ingested_hwm` SimpleAggregateFunction(max, DateTime64(3)) DEFAULT toDateTime64(0, 3)
)
ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMMDD(ingested_hwm)
ORDER BY (org, namespace, scope, user_id, operation, hour)
TTL toDateTime(ingested_hwm) + toIntervalDay(2)
SETTINGS ttl_only_drop_parts = 1, non_replicated_deduplication_window = 1000;

-- Folds both event stores once a minute by ingested_at, as
-- loom_telemetry.sli_minute_refresh does (045_request_sli.sql). The anonymous ids
-- match server.core.naming.ANONYMOUS_IDS.
CREATE MATERIALIZED VIEW IF NOT EXISTS loom.agent_spend_hourly_refresh
REFRESH EVERY 1 MINUTE APPEND TO loom.agent_spend_hourly
DEFINER = CURRENT_USER SQL SECURITY DEFINER
AS WITH
    greatest(
        (SELECT max(ingested_hwm) FROM loom.agent_spend_hourly
         WHERE org = '' AND namespace = '' AND scope = 'w'),
        now64(3) - toIntervalHour(25)) AS folded,
    (SELECT min(ingested_at)
     FROM (SELECT ingested_at FROM loom.agent_events
           WHERE upstream_cost_usd > 0 AND ts >= now64(3) - toIntervalDay(2)
             AND ingested_at > folded
           UNION ALL
           SELECT ingested_at FROM loom.agent_events_private
           WHERE upstream_cost_usd > 0 AND ts >= now64(3) - toIntervalDay(2)
             AND ingested_at > folded)) AS first_unfolded,
    least(if(first_unfolded > folded, first_unfolded + toIntervalHour(1), now64(3)),
          now64(3) - toIntervalSecond(70)) AS fold_to
SELECT
    org,
    namespace,
    if(grouping(uid) = 0, 'u', 'n') AS scope,
    uid AS user_id,
    operation,
    hour,
    sum(upstream_cost_usd) AS cost_usd,
    fold_to AS ingested_hwm
FROM (
    SELECT org, namespace, if(user_id IN ('', '-'), '', user_id) AS uid, operation,
           toDateTime(toStartOfHour(ts)) AS hour, upstream_cost_usd
    FROM loom.agent_events
    WHERE upstream_cost_usd > 0 AND ts >= now64(3) - toIntervalDay(2)
      AND ingested_at > folded AND ingested_at <= fold_to
    UNION ALL
    SELECT org, namespace, if(user_id IN ('', '-'), '', user_id) AS uid, operation,
           toDateTime(toStartOfHour(ts)) AS hour, upstream_cost_usd
    FROM loom.agent_events_private
    WHERE upstream_cost_usd > 0 AND ts >= now64(3) - toIntervalDay(2)
      AND ingested_at > folded AND ingested_at <= fold_to
)
GROUP BY GROUPING SETS ((org, namespace, operation, hour), (org, namespace, uid, hour))
HAVING NOT (grouping(uid) = 0 AND uid = '')
UNION ALL
SELECT
    '' AS org,
    '' AS namespace,
    'w' AS scope,
    '' AS user_id,
    '' AS operation,
    toDateTime(0) AS hour,
    toDecimal128(0, 6) AS cost_usd,
    fold_to AS ingested_hwm
HAVING fold_to > folded
-- One insert stream, squashed into one block whatever its size, so the refresh writes
-- one part: the sentinel and the rows it vouches for commit together.
SETTINGS max_insert_threads = 1, min_insert_block_size_rows = 1000000000000,
    min_insert_block_size_bytes = 0;
