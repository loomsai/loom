-- Under the Postgres memory authority, the governance outbox: one row per removal or
-- governance change, written in the change's transaction, or before the change's first
-- write when the change does not commit in Postgres (server/core/governance_journal.py,
-- docs/architecture/governance-journal.md). Rows hold ids, org-salted person hashes,
-- offsets and filters, never memory content; nothing deletes them yet. A deployment-wide
-- change has org ''.
CREATE TABLE IF NOT EXISTS loom.governance_outbox (
    org text COLLATE "C" NOT NULL,
    record_id uuid NOT NULL,
    committed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    namespace text COLLATE "C" NOT NULL DEFAULT '',
    kind text COLLATE "C" NOT NULL,
    effect text NOT NULL CHECK (effect IN ('restrictive', 'widening')),
    filed_on text NOT NULL CHECK (filed_on IN ('namespace', 'org', 'deployment')),
    change_id text COLLATE "C" NOT NULL,
    actor text NOT NULL DEFAULT '',
    config_generation text NOT NULL DEFAULT '',
    agent text COLLATE "C" NOT NULL DEFAULT '-',
    user_id text COLLATE "C" NOT NULL DEFAULT '-',
    session_id text COLLATE "C" NOT NULL DEFAULT '-',
    body text NOT NULL,                       -- canonical JSON, kept as written
    PRIMARY KEY (org, record_id)
);
CREATE INDEX IF NOT EXISTS governance_outbox_committed ON loom.governance_outbox (committed_at);
