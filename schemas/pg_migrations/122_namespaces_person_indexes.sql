-- The per-person reads of the namespace registry's head (`loom.namespaces`): sign-in,
-- refresh, the alias and grant-map reads and SCIM's owner checks find one person's rows on
-- an index instead of reading every row of the org. Built in the file's transaction: the
-- table is new in this release, and the upgrade's boot copies its rows in after the
-- migrations, so the file runs on an empty table.
--
-- Each index keys an email by its first 128 characters (`loom.email_key`, and
-- `loom.email_keys` for an array), and each read compares the whole value too
-- (`pg_registry.equals`): ClickHouse holds an email of any length, which the copy and the
-- writes must store all the same, and a btree entry holds at most 2,704 bytes. 128
-- characters of up to 4 bytes each beside an org of up to 2,048 bytes stay within the
-- 2,560 bytes of `pg.KEY_MAX_BYTES`, so the per-org indexes hold any row of an org a cell
-- holds (`cell.ORG_MAX_BYTES`). Without a cell an org name has no such bound: an org past
-- it beside an email key long in bytes can pass an index entry's limit, and such a row is
-- refused at its write and stops the boot copy. A read names the same function as its
-- index, so the key's length is written here alone.
CREATE OR REPLACE FUNCTION loom.email_key(t text) RETURNS text
    LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
    AS $$ SELECT left(t, 128) $$;
CREATE OR REPLACE FUNCTION loom.email_keys(texts text[]) RETURNS text[]
    LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
    AS $$ SELECT ARRAY(SELECT loom.email_key(t) FROM unnest(texts) AS t) $$;
--
-- An email's active accounts in every org, matched exactly: the deployment IdP's sign-in
-- names no org (`pg_sso_links.reaching`).
CREATE INDEX IF NOT EXISTS namespaces_contact_active
ON loom.namespaces (loom.email_key(contact_email)) WHERE active;
-- An owner's active accounts in every org, which SCIM's deactivation reads (`_orgs_beyond`
-- in server/auth/scim.py): keyed as the others, in place of the index on the whole value
-- that 115_namespace_grants.sql builds. A read of one org takes the folded index below.
DROP INDEX IF EXISTS loom.namespaces_owner_active;
CREATE INDEX IF NOT EXISTS namespaces_owner_active
ON loom.namespaces (loom.email_key(owner_email)) WHERE active;
-- A person's accounts in one org in any case, on the expressions the reads compare
-- (`pg_registry.folded`: ASCII letters folded alone, as ClickHouse's lower() does).
CREATE INDEX IF NOT EXISTS namespaces_owner_folded
ON loom.namespaces (org, loom.email_key(lower(owner_email COLLATE "C")));
CREATE INDEX IF NOT EXISTS namespaces_contact_folded
ON loom.namespaces (org, loom.email_key(lower(contact_email COLLATE "C")));
-- The rows that keep a spelling a release took away, which the grant map reads as a cap.
CREATE INDEX IF NOT EXISTS namespaces_released
ON loom.namespaces USING gin (loom.email_keys(released_aliases))
WHERE released_aliases <> '{}';
