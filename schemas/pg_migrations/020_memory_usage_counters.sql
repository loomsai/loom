-- The usage fold's counters of each memory, kept apart from its heads so a fold never
-- rewrites a head's row: a head read takes the greater of these and the row's own
-- (`pg_memory._counted`). Keyed like ClickHouse's `loom.memory_usage_totals`: a
-- namespace restored into itself under another agent holds one id under two keys, and
-- both keys read that memory's counters.
CREATE TABLE IF NOT EXISTS loom.memory_usage_counters (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    memory_id uuid NOT NULL,
    evidence_count bigint NOT NULL CHECK (evidence_count >= 0),
    recall_count bigint NOT NULL CHECK (recall_count >= 0),
    -- Whole seconds, naive UTC, as a head's row keeps it.
    last_recalled_at timestamp,
    PRIMARY KEY (org, namespace, memory_id)
) WITH (fillfactor = 90);
