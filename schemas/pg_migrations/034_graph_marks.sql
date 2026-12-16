-- The entity graph's marks under the Postgres authority, kept beside the KeeperMap
-- loom.graph_projections while builds that know only the KeeperMap still serve
-- (server/memory/store/graph_projections.py; docs/architecture/rolling-upgrades.md,
-- "The entity graph's marks in Postgres").

-- One row per graph projection in flight. A begin deletes its namespace's rows older than
-- the stale bound before it inserts its own, so a dead process's row is cleared without
-- a sweep. Stamps are this Postgres's clock.
CREATE TABLE IF NOT EXISTS loom.graph_inflight (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    token uuid NOT NULL,
    started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (org, namespace, token)
) WITH (fillfactor = 80, autovacuum_vacuum_scale_factor = 0, autovacuum_vacuum_threshold = 1000);

-- Each namespace's graph writes: a walk remembered at one generation is not served at
-- another, whatever the clocks say.
CREATE TABLE IF NOT EXISTS loom.graph_writes (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    generation bigint NOT NULL,
    written_at timestamptz NOT NULL,
    PRIMARY KEY (org, namespace)
) WITH (fillfactor = 80, autovacuum_vacuum_scale_factor = 0, autovacuum_vacuum_threshold = 1000);
