-- The cell's jobs under the Postgres authority, one row per job of every kind
-- (docs/architecture/storage-layout.md, "Jobs"; server/core/jobs.py).
--
-- A job is `ready` until a claim takes it, `running` under the claim's lease, then `done`,
-- `failed` or `cancelled`; a failed attempt with a retry is `ready` again. `lease_until`
-- is, on the database clock, when a ready job falls due and when a running job's lease
-- ends: a claim takes a running job past it again, in place. `fenced_until` is when a ready
-- job's last run stopped sending, which an erasure waits out. `token` fences a run: each
-- claim, cancel and erasure raises it. `namespace` is the namespace the job acts in ('' for
-- none). `payload` holds the kind's arguments; its `users` and `memories` keys, which
-- job_users and job_memories index, hold the content erasure and redaction reach.
CREATE TABLE IF NOT EXISTS loom.jobs (
    org text COLLATE "C" NOT NULL,
    id uuid NOT NULL,
    kind text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL DEFAULT '',
    state text NOT NULL DEFAULT 'ready'
        CHECK (state IN ('ready', 'running', 'done', 'failed', 'cancelled')),
    lease_until timestamptz NOT NULL DEFAULT now(),
    fenced_until timestamptz,
    token bigint NOT NULL DEFAULT 0,
    attempts integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    fair_key text COLLATE "C" NOT NULL DEFAULT '',
    serial_key text COLLATE "C",
    dedup_key text COLLATE "C",
    payload jsonb NOT NULL DEFAULT '{}',
    last_error text NOT NULL DEFAULT '',
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at timestamptz,
    PRIMARY KEY (org, id)
) WITH (fillfactor = 80);
-- The claim: a kind's jobs a claim may take, by org, then by when each falls due.
CREATE INDEX IF NOT EXISTS jobs_due ON loom.jobs (kind, org, lease_until)
    WHERE state IN ('ready', 'running');
-- A kind that runs one job at a time per key: one running job per serial key.
CREATE UNIQUE INDEX IF NOT EXISTS jobs_serial ON loom.jobs (org, kind, serial_key)
    WHERE state = 'running' AND serial_key IS NOT NULL;
-- One job no run has started per dedup key: work enqueued after a run started is a job of
-- its own.
CREATE UNIQUE INDEX IF NOT EXISTS jobs_dedup ON loom.jobs (org, kind, dedup_key)
    WHERE state = 'ready' AND attempts = 0 AND dedup_key IS NOT NULL;
-- A namespace's jobs: its erasure and the in-use check of its name.
CREATE INDEX IF NOT EXISTS jobs_by_namespace ON loom.jobs (org, namespace);
-- The retention sweeps: a kind's finished jobs, and its jobs by enqueue, oldest first.
CREATE INDEX IF NOT EXISTS jobs_finished ON loom.jobs (kind, finished_at)
    WHERE finished_at IS NOT NULL;
CREATE INDEX IF NOT EXISTS jobs_created ON loom.jobs (kind, created_at);
-- Rewritten at every claim, renewal and save: vacuumed by a fixed count of dead rows.
ALTER TABLE loom.jobs
    SET (autovacuum_vacuum_scale_factor = 0, autovacuum_vacuum_threshold = 1000);

-- The users whose content a job's payload carries (`payload->'users'`): a user's erasure
-- finds the jobs here.
CREATE TABLE IF NOT EXISTS loom.job_users (
    org text COLLATE "C" NOT NULL,
    user_id text COLLATE "C" NOT NULL,
    job_id uuid NOT NULL,
    PRIMARY KEY (org, user_id, job_id),
    FOREIGN KEY (org, job_id) REFERENCES loom.jobs (org, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS job_users_by_job ON loom.job_users (org, job_id);

-- The memories whose content a job's payload carries (`payload->'memories'`), by namespace
-- and id, since a memory id is not unique within an org, with the user the memory belongs
-- to: a redaction, a namespace's erasure and the user's erasure find the jobs here.
CREATE TABLE IF NOT EXISTS loom.job_memories (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    memory_id uuid NOT NULL,
    job_id uuid NOT NULL,
    user_id text COLLATE "C" NOT NULL,
    PRIMARY KEY (org, namespace, memory_id, job_id),
    FOREIGN KEY (org, job_id) REFERENCES loom.jobs (org, id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS job_memories_by_job ON loom.job_memories (org, job_id);
CREATE INDEX IF NOT EXISTS job_memories_by_user ON loom.job_memories (org, user_id, job_id);
