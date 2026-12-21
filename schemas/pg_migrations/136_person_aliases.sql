-- The extra addresses of a person under the Postgres authority (server/auth/pg_alias_rows.py),
-- beside the account rows they extend (loom.namespaces, loom.sso_links): one row per
-- (org, person, address), rewritten in place by a change at a higher version. `person` is
-- the person's login handle and `address` an email, both in lower case, so a person's rows
-- are read on the primary key and an address's on `person_aliases_by_address`. `state`
-- `pending` admits nothing, `verified` makes the address one of the person's verified
-- spellings, and `removed` is kept, so a later lookup still finds an address that was a
-- person's. Copied from ClickHouse by the upgrade's one-time boot step
-- `table_copied:person_aliases` (server/core/mode_steps.py). A user erasure deletes a
-- person's rows.
CREATE TABLE IF NOT EXISTS loom.person_aliases (
    org text COLLATE "C" NOT NULL,
    person text COLLATE "C" NOT NULL,
    address text COLLATE "C" NOT NULL,
    origin text COLLATE "C" NOT NULL CHECK (origin IN ('admin', 'directory')),
    state text COLLATE "C" NOT NULL CHECK (state IN ('pending', 'verified', 'removed')),
    entered_by text COLLATE "C" NOT NULL DEFAULT '',
    proved_at timestamptz(3),
    version bigint NOT NULL CHECK (version >= 0),
    PRIMARY KEY (org, person, address)
);

CREATE INDEX IF NOT EXISTS person_aliases_by_address ON loom.person_aliases (org, address);
