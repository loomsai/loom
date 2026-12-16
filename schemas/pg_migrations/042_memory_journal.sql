-- The memory journal, its floor, the writers' staged vectors and the redactions applied to
-- ClickHouse history (docs/architecture/storage-authority.md, "The journal and the vector
-- stage"). No build writes them yet: each table's erasers and its redaction ship before its
-- first writer, so no build that runs beside a writer leaves its rows behind.

-- Each commit's payload, append-only, partitioned by the hour of the commit. The partition
-- worker (`server/memory/workers/pg_journal_partitions.py`) adds each hour's partition 48
-- hours ahead and drops past ones that hold no row; there is no default partition. No
-- foreign key points here, so a partition's DDL locks no other table.
CREATE TABLE IF NOT EXISTS loom.memory_journal (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    seq bigint NOT NULL,
    committed_at timestamptz NOT NULL,
    user_id text COLLATE "C" NOT NULL,
    agent text COLLATE "C" NOT NULL,
    session_id text COLLATE "C" NOT NULL,
    memory_key text COLLATE "C" NOT NULL,
    memory_id uuid NOT NULL,
    version bigint NOT NULL,
    content_sha256 text NOT NULL,
    actor text NOT NULL,
    source_class text NOT NULL,
    request_id text NOT NULL DEFAULT '',
    -- {"row": <the loom.memory row, without its default fields>, "audit": <its audit row>}
    payload jsonb NOT NULL,
    PRIMARY KEY (org, namespace, seq, committed_at)
) PARTITION BY RANGE (committed_at);
-- A user erasure's rows across the org's namespaces.
CREATE INDEX IF NOT EXISTS memory_journal_by_user ON loom.memory_journal (org, user_id);
-- An erasure page's and a redaction's rows by memory id.
CREATE INDEX IF NOT EXISTS memory_journal_by_id ON loom.memory_journal (org, memory_id);

-- Per namespace, the highest seq of any dropped journal partition; empty until a partition
-- holding rows is dropped.
CREATE TABLE IF NOT EXISTS loom.memory_journal_floor (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    through_seq bigint NOT NULL,
    PRIMARY KEY (org, namespace)
);

-- A delivery's commit time, which names the journal partition of its revision, and whether
-- its revision is sent alone.
ALTER TABLE loom.memory_deliveries
    ADD COLUMN IF NOT EXISTS committed_at timestamptz,
    ADD COLUMN IF NOT EXISTS isolate boolean NOT NULL DEFAULT false;

-- The writer's vectors for one version until a send publishes them. UNLOGGED: no WAL and no
-- standby copy, so the table is empty after a crash or a failover. Deleted with its memory
-- by an erasure, and with its version by a redaction.
CREATE UNLOGGED TABLE IF NOT EXISTS loom.memory_vector_stage (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    agent text COLLATE "C" NOT NULL,
    user_id text COLLATE "C" NOT NULL DEFAULT '-',
    session_id text COLLATE "C" NOT NULL DEFAULT '-',
    memory_id uuid NOT NULL,
    version bigint NOT NULL,
    content_sha256 text NOT NULL,
    embedding_model text NOT NULL,
    -- BFloat16, as ClickHouse stores them.
    embedding bytea NOT NULL,
    key_embedding bytea NOT NULL,
    staged_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (org, namespace, memory_id, version)
) WITH (autovacuum_vacuum_scale_factor = 0, autovacuum_vacuum_threshold = 5000);
CREATE INDEX IF NOT EXISTS memory_vector_stage_at ON loom.memory_vector_stage (staged_at);

-- The redactions applied to ClickHouse history reads, with the redacted version's identity,
-- kept to the journal's horizon. Deleted by an erasure of its memory.
CREATE TABLE IF NOT EXISTS loom.memory_redactions (
    org text COLLATE "C" NOT NULL,
    memory_id uuid NOT NULL,
    version bigint NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    agent text COLLATE "C" NOT NULL,
    user_id text COLLATE "C" NOT NULL,
    session_id text COLLATE "C" NOT NULL,
    redacted_at timestamptz NOT NULL DEFAULT now(),
    reason text NOT NULL DEFAULT '',
    PRIMARY KEY (org, memory_id, version)
);
CREATE INDEX IF NOT EXISTS memory_redactions_at ON loom.memory_redactions (redacted_at);
