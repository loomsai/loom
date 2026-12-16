-- Lease rows in Postgres mode: `RowLease` in server/core/leases.py. No memory content.
CREATE SEQUENCE IF NOT EXISTS loom.lease_tokens AS bigint;

CREATE TABLE IF NOT EXISTS loom.leases (
    name text COLLATE "C" PRIMARY KEY,
    holder text NOT NULL,
    nonce uuid NOT NULL,
    token bigint NOT NULL,
    acquired_at timestamptz NOT NULL,
    renewed_at timestamptz NOT NULL,
    ttl_s real NOT NULL
) WITH (fillfactor = 80, autovacuum_vacuum_scale_factor = 0, autovacuum_vacuum_threshold = 5000);
