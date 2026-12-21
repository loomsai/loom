-- Namespace grants under the Postgres authority (server/core/pg_grants.py): the head of
-- every grant row, copied once from the ClickHouse table of the same name at the first
-- boot, which leaves that table's rows frozen. The columns are the ClickHouse table's,
-- under the same names and defaults (tests/unit/test_pg_grants.py keeps the two alike).
-- `version` is set by Postgres under the row lock, or kept from a versioned write, so an
-- exported row orders as ClickHouse's did.
CREATE TABLE IF NOT EXISTS loom.namespace_grants (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    subject text COLLATE "C" NOT NULL,
    role text NOT NULL DEFAULT '',
    granted_at timestamptz(0) NOT NULL DEFAULT date_trunc('second', now()),
    granted_by text NOT NULL DEFAULT '',
    revoked_at timestamptz(0),
    version bigint NOT NULL DEFAULT 0 CHECK (version >= 0),
    status text NOT NULL DEFAULT 'active',
    pending_role text,
    pending_since timestamptz(0),
    PRIMARY KEY (org, namespace, subject)
) WITH (fillfactor = 90);
-- A subject's rows in any case: the grant reads match a spelling as ClickHouse's lower()
-- does, ASCII letters alone, which lower() on a "C" column also does. Led by the subject,
-- so SCIM's search of every org for a deactivated subject reads one range.
CREATE INDEX IF NOT EXISTS namespace_grants_by_subject
ON loom.namespace_grants (lower(subject), org);
-- The rows a user issued, which a user erasure rewrites (`rows_granted_by`).
CREATE INDEX IF NOT EXISTS namespace_grants_by_granter
ON loom.namespace_grants (org, granted_by);
-- The active accounts a subject owns in every org, which SCIM's deactivation reads beside
-- the subject's grants.
CREATE INDEX IF NOT EXISTS namespaces_owner_active
ON loom.namespaces (owner_email) WHERE active;
