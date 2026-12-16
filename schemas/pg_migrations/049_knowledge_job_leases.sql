-- A run holds its knowledge ingestion job until `lease_until`, on the Postgres clock: a
-- take claims a job only once its lease has passed, raises `lease_token` and sets it, the
-- run renews it while it runs and clears it when it ends (`pg_jobs.JobLease`). The worker
-- takes no KeeperMap lease on the job's id under this authority.
ALTER TABLE loom.knowledge_jobs
    ADD COLUMN IF NOT EXISTS lease_until timestamptz NOT NULL DEFAULT '-infinity';

-- A run of the build before this one held a processing job by a KeeperMap key, which a
-- run that stopped with a write in flight leaves to expire: each processing job is leased
-- for that key's TTL (`ingest_run.JOB_LEASE_S`) from this boot, so no run takes it sooner.
UPDATE loom.knowledge_jobs SET lease_until = now() + interval '120 seconds'
WHERE state = 'processing';
