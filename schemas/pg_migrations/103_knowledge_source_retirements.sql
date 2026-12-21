-- Under the Postgres authority, the document sources' retirement queue and exclusion lists
-- (server/knowledge/store/pg_source_retirements.py, pg_source_exclusions.py), which
-- ClickHouse keeps as `knowledge_source_retire:<source id>` and
-- `knowledge_source_exclusions:<name>` rows of loom.code_index_state. The first boot under
-- the Postgres authority copies those rows (server/knowledge/app/sources_boot.py) and
-- leaves them in place.
--
-- knowledge_source_retirements: one row per pending retirement of a removed source's
-- copies, under their home as `namespace` (the source's namespace's mirror, or that
-- namespace itself for an assigned source), as the ClickHouse row's namespace is, and the
-- removed source's id, so a source added again under the name never takes it over. The
-- source's own namespace is `source_namespace`. A finished retirement deletes its row:
-- every row is pending. `queued_at` is NULL for an entry queued without one. `org_cursor`
-- is the org's SHA-256 in upper-case hex, as ClickHouse spells `hex(SHA256(org))`.
CREATE TABLE IF NOT EXISTS loom.knowledge_source_retirements (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    source_id text COLLATE "C" NOT NULL,
    source_namespace text COLLATE "C" NOT NULL,
    name text COLLATE "C" NOT NULL,
    kind text COLLATE "C" NOT NULL,
    reason text COLLATE "C" NOT NULL,
    queued_at timestamptz,
    org_cursor text COLLATE "C" NOT NULL,
    PRIMARY KEY (org, namespace, source_id)
);
-- The retirement worker's walk of the queue across orgs, by source id and then the org's
-- hash, resumed from a cursor that names no org. It leads with the walk's order rather
-- than the org, so one org's entries do not hold back another's.
CREATE INDEX IF NOT EXISTS knowledge_source_retirements_walk
    ON loom.knowledge_source_retirements (source_id, org_cursor);

-- knowledge_source_exclusions: one row per source name, holding the id of the source the
-- list was written for and the list's encoded JSON text, read and written whole. A write
-- rewrites the row in place and changes no indexed column, so it keeps room on the page.
CREATE TABLE IF NOT EXISTS loom.knowledge_source_exclusions (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    name text COLLATE "C" NOT NULL,
    source_id text COLLATE "C" NOT NULL DEFAULT '',
    detail text NOT NULL DEFAULT '',
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (org, namespace, name)
) WITH (fillfactor = 90);
