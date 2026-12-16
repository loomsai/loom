-- The usage meter, the billing record: each process's running total per org, UTC day and
-- meter (server/observability/usage_meter.py, docs/operations/billing.md). A process writes
-- the current total of every key that changed since its last landed flush, under a version
-- that only grows within the process, so a retried or late flush is superseded by the next
-- one and a read takes argMax(value, version) per (org, day, meter, process) before merges
-- have kept one row each. `process` is a uuid4 made fresh in each process, so a restart
-- starts new rows rather than resetting an old one.
--
-- It keeps only `org` of the identity tuple: it is a per-org aggregate, as
-- loom_telemetry.sli_minute is, and what an invoice reads; per-namespace and per-agent
-- spend stays in cost.summary (docs/architecture/storage-layout.md).
--
-- Every row of a part lies in one month's partition, so the 400-day TTL drops whole parts
-- (ttl_only_drop_parts) instead of rewriting them. N-1 writes nothing here.
CREATE TABLE IF NOT EXISTS loom.usage_meter
(
    `org` LowCardinality(String),
    `day` Date,
    `meter` LowCardinality(String),
    `process` UUID,
    `version` UInt64,
    `value` Int64
)
ENGINE = ReplacingMergeTree(version)
PARTITION BY toYYYYMM(day)
ORDER BY (org, day, meter, process)
TTL day + toIntervalDay(400)
SETTINGS ttl_only_drop_parts = 1, non_replicated_deduplication_window = 1000;
