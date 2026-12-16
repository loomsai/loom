-- The writer of a cell's loom.orgs: the org_directory_sync worker copies each of the cell's
-- rows from the router's org directory (docs/architecture/cells.md, "The org directory").
-- A build of 022 reads only org and state.

-- The directory row's fields, so a reload after a directory restore can post back a row
-- the restore rewound. NULL origin and version: no directory row was copied.
ALTER TABLE loom.orgs ADD COLUMN IF NOT EXISTS display_name text NOT NULL DEFAULT '';
ALTER TABLE loom.orgs ADD COLUMN IF NOT EXISTS legacy_name boolean NOT NULL DEFAULT false;
ALTER TABLE loom.orgs ADD COLUMN IF NOT EXISTS origin text;
ALTER TABLE loom.orgs ADD COLUMN IF NOT EXISTS version bigint;
ALTER TABLE loom.orgs ADD COLUMN IF NOT EXISTS created_at timestamptz;
ALTER TABLE loom.orgs ADD COLUMN IF NOT EXISTS updated_at timestamptz;

-- A writer takes each change_seq from here under the registry's seq lock held to commit
-- (`org_registry.ORGS_SEQ_LOCK`), so a reader that has seen seq N has seen every commit
-- below N.
CREATE SEQUENCE IF NOT EXISTS loom.orgs_change_seq;

-- The sync worker's place in the directory's feed: the mutation generation it read under
-- and the last feed seq it applied, written in the transaction that applies the rows.
CREATE TABLE IF NOT EXISTS loom.org_sync_state (
    cell text COLLATE "C" PRIMARY KEY,
    generation uuid,
    seq bigint NOT NULL
);

-- When the closing backfill pass found every org placed here registered: set once, after
-- one fence window past required_at's commit.
ALTER TABLE loom.org_registry_state ADD COLUMN IF NOT EXISTS backfilled_at timestamptz;
