-- loom.memory_usage_events joins the retention module with one global window
-- (retention_memory_usage_events_days, off by default). The table never carried a TTL,
-- so its recorded default is forever: the first window set counts as a lowering, and the
-- retention_recalc worker recalculates every partition's expiry, so the months written
-- before it leave too. The row has the lowest version, so the reconcile pass's first
-- record replaces it whatever the clocks.
INSERT INTO loom.retention_tables (table_name, default_days, updated_at)
SELECT 'loom.memory_usage_events', 65535, toDateTime64(0, 3)
WHERE (SELECT count() FROM loom.retention_tables WHERE table_name = 'loom.memory_usage_events') = 0;
