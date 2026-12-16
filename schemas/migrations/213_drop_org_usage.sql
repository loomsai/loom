-- A ClickHouse-only deployment holds no org to a memories or documents limit, and the
-- Postgres authority keeps its counts in Postgres (loom.org_usage_counts), so nothing reads
-- or writes this table.
DROP TABLE IF EXISTS loom.org_usage;
