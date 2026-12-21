-- One heartbeat row per running Loom process under the Postgres authority
-- (server/core/instances.py, server/core/pg_instances.py): its build and schema version, the
-- fingerprints of what must match across the deployment, whether it serves traffic, the
-- workers lease it contends for and its start time, renewed every
-- LOOM_INSTANCE_HEARTBEAT_SECONDS. `heartbeat_at` is Postgres's clock. The upgrade's one-time
-- step copies the rows of ClickHouse's KeeperMap table of the same name, which then stays as
-- it was. The workers leader deletes a row an hour past its last beat, but the newest of each
-- schema version. No secondary index and room left on each page, so a beat updates its row
-- in place (a HOT update). No content: build, host and fingerprints.
CREATE TABLE IF NOT EXISTS loom.instances (
    instance_id text COLLATE "C" PRIMARY KEY,
    deployment smallint NOT NULL,
    label text NOT NULL,
    host text NOT NULL,
    pid integer NOT NULL,
    build_commit text NOT NULL,
    schema_version integer NOT NULL,
    serving boolean NOT NULL,
    workers_lease text NOT NULL,
    settings_fp text NOT NULL,
    keys_fp text NOT NULL,
    config_fp text NOT NULL,
    started_at timestamptz(3) NOT NULL,
    heartbeat_at timestamptz(3) NOT NULL,
    stopped boolean NOT NULL
) WITH (fillfactor = 80);
