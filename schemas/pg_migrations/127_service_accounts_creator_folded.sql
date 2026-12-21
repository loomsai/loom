-- A person's tokens in one org in any case, in place of the index on `lower(created_by)`,
-- whose fold follows the database's locale. `created_by_folded` holds the creator that the
-- server lowered (`str.lower()`), as ClickHouse-only's lowerUTF8 lowers it, for a person's
-- inheriting tokens and the tokens a user erasure counts. The reads that fold as
-- ClickHouse's lower() does fold ASCII letters alone, under "C" (`pg_registry.folded`), on
-- the expression index. Built in the file's transaction, and the column takes no default:
-- the table is new in this release, and the upgrade's boot copies its rows in after the
-- migrations, so the file runs on an empty table and a write that leaves the column out
-- is refused.
DROP INDEX IF EXISTS loom.service_accounts_creator;
ALTER TABLE loom.service_accounts
    ADD COLUMN IF NOT EXISTS created_by_folded text COLLATE "C" NOT NULL;
CREATE INDEX IF NOT EXISTS service_accounts_creator_folded
    ON loom.service_accounts (org, created_by_folded);
CREATE INDEX IF NOT EXISTS service_accounts_creator_ascii
    ON loom.service_accounts (org, lower(created_by COLLATE "C"));
