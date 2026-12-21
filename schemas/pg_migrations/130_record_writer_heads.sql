-- A requirement, hypothesis or experiment record is its writer's own, so a key of those
-- schemas holds one head for each writer (agent, user and session), and a key of any other
-- schema holds one head (server/memory/store/pg_records.py, PER_WRITER). The writer joins
-- the primary key 111_records.sql set, and a partial unique index keeps one head a key for
-- the other schemas.
ALTER TABLE loom.records DROP CONSTRAINT IF EXISTS records_pkey;
ALTER TABLE loom.records ADD CONSTRAINT records_pkey
    PRIMARY KEY (org, namespace, schema_name, memory_key, identity_agent, user_id, session_id);
CREATE UNIQUE INDEX IF NOT EXISTS records_one_a_key
    ON loom.records (org, namespace, schema_name, memory_key)
    WHERE schema_name NOT IN ('requirement', 'hypothesis', 'experiment');
