-- Under the Postgres authority, the schema checks' definitions: one row per attached
-- target, its definition, deleted when the check is detached
-- (server/knowledge/store/pg_schema_checks.py). A set writes it in one transaction under
-- the namespace's lock, so the ceiling and the equal-definition answer are exact. Each
-- run's result stays an appended row of the ClickHouse table loom.knowledge_schema_checks.
-- `objects` is the JSON text the writer stores, not jsonb. The first boot under the
-- Postgres authority copies each attached target's newest ClickHouse definition
-- (`server/knowledge/app/schema_checks_boot.py`).
CREATE TABLE IF NOT EXISTS loom.knowledge_schema_checks (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    target_kind text COLLATE "C" NOT NULL,
    target_key text COLLATE "C" NOT NULL,
    agent text COLLATE "C" NOT NULL DEFAULT '-',
    user_id text COLLATE "C" NOT NULL DEFAULT '-',
    session_id text COLLATE "C" NOT NULL DEFAULT '-',
    definition_id uuid NOT NULL,
    at timestamptz(3) NOT NULL,
    target_sha256 text COLLATE "C" NOT NULL DEFAULT '',
    target_version bigint NOT NULL DEFAULT 0,
    source_name text COLLATE "C" NOT NULL DEFAULT '',
    objects text NOT NULL DEFAULT '[]',
    actor text COLLATE "C" NOT NULL,
    source_class text COLLATE "C" NOT NULL,
    PRIMARY KEY (org, namespace, target_kind, target_key, agent)
) WITH (fillfactor = 90);
-- A user erasure's rewrite of the rows the user wrote, in any namespace of the org.
CREATE INDEX IF NOT EXISTS knowledge_schema_checks_by_actor
    ON loom.knowledge_schema_checks (org, actor);
