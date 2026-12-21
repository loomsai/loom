-- One upstream budget per (org, credential, upstream, method class): the state every process
-- draws from under the Postgres memory authority (server/core/upstream_budget.py,
-- docs/architecture/upstream-budgets.md). Written only by a compare-and-set on
-- fencing_token; a grant commits synchronously. Ids, rates and times: no memory content.
-- Every draw rewrites its row, so the table leaves a fifth of each page free for the next
-- version and is vacuumed by a fixed count of dead rows, as loom.leases is.
CREATE TABLE IF NOT EXISTS loom.upstream_budgets (
    org text COLLATE "C" NOT NULL,
    credential_id text COLLATE "C" NOT NULL,   -- the credential's id, never its secret
    upstream text COLLATE "C" NOT NULL,        -- the client's upstream, a source kind
    method_class text COLLATE "C" NOT NULL,    -- 'default' or a class of the upstream's client
    fencing_token bigint NOT NULL DEFAULT 0,   -- raised by every write; one lands only on the token it read
    tat timestamptz NOT NULL DEFAULT '-infinity',  -- the GCRA's theoretical arrival time
    declared_rps double precision,             -- the last declared limit a draw carried; shown, never learned
    header_rps double precision,               -- from the upstream's rate-limit headers
    learned_rps double precision,              -- the learned rate; NULL at the cap
    clean_since timestamptz NOT NULL DEFAULT '-infinity',  -- start of the window with no throttle
    last_decrease timestamptz NOT NULL DEFAULT '-infinity',
    paused_until timestamptz,                  -- judged on the Postgres clock
    shares jsonb NOT NULL DEFAULT '{}',        -- principal digest -> {weight, cls, seen, tat}
    holds jsonb NOT NULL DEFAULT '{}',         -- holder -> {principal digest, rps, until}
    throttled jsonb NOT NULL DEFAULT '[]',     -- [hour, count] for the last 24 hours
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    PRIMARY KEY (org, credential_id, upstream, method_class)
) WITH (fillfactor = 80, autovacuum_vacuum_scale_factor = 0, autovacuum_vacuum_threshold = 1000);
