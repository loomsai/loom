-- Under the Postgres authority, the namespaces' record schemas
-- (server/memory/store/pg_record_schemas.py), which ClickHouse keeps as loom.memory_schemas
-- and loom.memory_schema_fields. One row per schema name holds its current schema id and
-- that schema's fields as one JSON text list, read and written with the row: a register
-- replaces the row with a new schema id, a proposal takes the name only while no active
-- schema holds it, and an added field is appended under the row's lock. Every statement
-- reads the row by its name, so no index reads the schema id. `description`,
-- `created_by` and `fields` hold JSON text (json.dumps), which Postgres stores for any
-- string. The first boot under the Postgres authority copies the ClickHouse rows
-- (server/memory/app/record_schemas_boot.py) and leaves them in place. A row is rewritten
-- in place by an approval or an added field and changes no indexed column, so it keeps
-- room on the page.
CREATE TABLE IF NOT EXISTS loom.record_schemas (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    name text COLLATE "C" NOT NULL,
    schema_id uuid NOT NULL,
    description text NOT NULL DEFAULT '""',
    status text COLLATE "C" NOT NULL,
    version bigint NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    created_by text NOT NULL DEFAULT '""',
    tombstoned_at timestamptz,
    fields text NOT NULL DEFAULT '[]',
    PRIMARY KEY (org, namespace, name)
) WITH (fillfactor = 90);
