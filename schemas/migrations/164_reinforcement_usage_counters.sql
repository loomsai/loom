-- The usage counters a read orders one writer's rows by, and the time a usage event's
-- totals arrived (docs/architecture/clickhouse.md, "Usage counters").
--
-- loom.memory_reinforcement.memory_id, evidence_total, recall_total, last_recalled_at: the
-- usage totals of the memory the fold last wrote the row for, as it read them: the sums of
-- its evidence and recall events and its last recall (the epoch when never recalled). The
-- table's key leads with the writer, so `memory.list` by score and the stack's recent
-- section read one writer's rows of it, where `loom.memory_usage_totals`, keyed by
-- memory_id, spreads them over the namespace. A build that predates the columns names no
-- value for them: its rows hold the zero id, which no memory has, so a read takes the
-- `loom.memory` row's own counters, which that build's fold still writes.
ALTER TABLE loom.memory_reinforcement
    ADD COLUMN IF NOT EXISTS `memory_id` UUID,
    ADD COLUMN IF NOT EXISTS `evidence_total` UInt32 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `recall_total` UInt32 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `last_recalled_at` DateTime DEFAULT toDateTime(0);

-- loom.memory_usage_totals.bumped_at: when the event reached ClickHouse, not the `ts` it
-- was recorded at. The usage fold's cursor runs on it, so an event that lands late (a
-- flush requeued while ClickHouse refused inserts) moves its memory past the fold's
-- watermark and is folded on the next pass. No reader takes it as an event time.
ALTER TABLE loom.memory_usage_totals_mv MODIFY QUERY
SELECT
    memory_id,
    org,
    namespace,
    multiIf(event_type = 'evidence', event_count, 0) AS evidence_count,
    multiIf(event_type = 'recall', event_count, 0) AS recall_count,
    multiIf(event_type = 'used', event_count, 0) AS used_count,
    multiIf(event_type = 'harm', event_count, 0) AS harm_count,
    if(event_type = 'recall', ts, toDateTime(0)) AS last_recalled_at,
    now() AS bumped_at
FROM loom.memory_usage_events;
