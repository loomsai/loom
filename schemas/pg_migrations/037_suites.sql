-- A namespace's regression suites under the Postgres authority, written in one
-- transaction with their rows in loom.knowledge_suites, loom.knowledge_suite_results and
-- loom.knowledge_suite_drafts while builds that know only ClickHouse still serve
-- (server/knowledge/store/pg_suites.py; docs/architecture/rolling-upgrades.md, "The
-- regression suites in Postgres"). `id` is the row's id in both stores; a row the
-- backfill copied from a build that wrote ClickHouse alone has `copied` set and an id
-- derived from its columns.

CREATE TABLE IF NOT EXISTS loom.suite_revisions (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    suite text COLLATE "C" NOT NULL,
    revision integer NOT NULL,
    memory_keys text[] NOT NULL,
    memory_key_prefixes text[] NOT NULL,
    case_ids text[] NOT NULL,
    case_kinds text[] NOT NULL,
    cases text NOT NULL,
    -- 0 or 1, or -1 for a revision that states no requirement.
    required smallint NOT NULL,
    source_uris text[] NOT NULL,
    source_uri_prefixes text[] NOT NULL,
    -- 1 when the revision states its document selection, -1 when it does not.
    documents_stated smallint NOT NULL,
    written_by text NOT NULL,
    written_at timestamptz NOT NULL,
    id uuid NOT NULL,
    copied boolean NOT NULL DEFAULT false,
    PRIMARY KEY (org, namespace, suite, revision)
);

CREATE TABLE IF NOT EXISTS loom.suite_result_sets (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    memory_key text COLLATE "C" NOT NULL,
    suite text COLLATE "C" NOT NULL,
    content_sha256 text NOT NULL,
    suite_revision integer NOT NULL,
    case_ids text[] NOT NULL,
    candidate text[] NOT NULL,
    baseline text[] NOT NULL,
    config jsonb NOT NULL,
    runner text NOT NULL,
    -- 'memory' or 'document': what memory_key names.
    target_kind text NOT NULL,
    recorded_at timestamptz NOT NULL,
    id uuid NOT NULL,
    copied boolean NOT NULL DEFAULT false,
    PRIMARY KEY (org, namespace, memory_key, suite, recorded_at, id)
);

CREATE TABLE IF NOT EXISTS loom.suite_drafts (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    suite text COLLATE "C" NOT NULL,
    case_id text COLLATE "C" NOT NULL,
    -- The draft as one case in canonical JSON; '' on a dismissal.
    content text NOT NULL,
    drafted_by text NOT NULL,
    drafted_at timestamptz NOT NULL,
    id uuid NOT NULL,
    copied boolean NOT NULL DEFAULT false,
    PRIMARY KEY (org, namespace, suite, case_id, drafted_at, id)
);

-- The backfill's progress, one row: every ClickHouse-only row stamped before
-- `copied_through` minus the margin is in the tables above. `pg_only_since` is set by the
-- first boot of a build that writes Postgres alone, and never cleared. A walk over the
-- namespaces that has not ended yet keeps its start and the last namespace it copied, so
-- the next pass goes on from there; NULL and '' between walks.
CREATE TABLE IF NOT EXISTS loom.suites_backfill (
    id boolean PRIMARY KEY DEFAULT true CHECK (id),
    copied_through timestamptz,
    pg_only_since timestamptz,
    walk_started timestamptz,
    walk_org text COLLATE "C" NOT NULL DEFAULT '',
    walk_namespace text COLLATE "C" NOT NULL DEFAULT ''
);

-- One row per suite insert that may still land in ClickHouse: committed before the
-- insert is sent and deleted in the write's own commit, so an erasure waits until
-- `until` for a write that ended without its commit. A send deletes its namespace's
-- expired rows.
CREATE TABLE IF NOT EXISTS loom.suite_sends (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    token uuid NOT NULL,
    until timestamptz NOT NULL,
    PRIMARY KEY (org, namespace, token)
) WITH (fillfactor = 80, autovacuum_vacuum_scale_factor = 0, autovacuum_vacuum_threshold = 1000);
