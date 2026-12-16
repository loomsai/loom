-- The platform's org registry (docs/architecture/cells.md, "The org directory"): a row per
-- org beside its placement, and a feed of the orgs whose placement or row changed, in
-- commit order, which each cell's sync worker copies into its loom.orgs. It holds org names
-- and lifecycle fields, never a subject, an email or memory content, so the directory
-- still needs no erasure step.

-- state and origin have no CHECK: the router writes them from closed lists, and a value a
-- later build adds would otherwise need a migration that drops and replaces the CHECK.
CREATE TABLE IF NOT EXISTS loom_router.org_directory (
    org text COLLATE "C" PRIMARY KEY REFERENCES loom_router.placements (org),
    state text NOT NULL,
    display_name text NOT NULL,
    -- A name outside the rule for new orgs (a DNS label, not reserved): it serves, and
    -- gets no org host.
    legacy_name boolean NOT NULL DEFAULT false,
    origin text NOT NULL,
    -- The create request's SHA-256: with the name, its idempotency key. NULL for a row no
    -- create made (backfill, configuration).
    request_hash bytea,
    version bigint NOT NULL,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now()
);

-- One row per org, its seq the last change's. A cell reads `seq > cursor` in seq order.
CREATE SEQUENCE IF NOT EXISTS loom_router.org_feed_seq;
CREATE TABLE IF NOT EXISTS loom_router.org_feed (
    org text COLLATE "C" PRIMARY KEY,
    seq bigint NOT NULL UNIQUE
);

-- Every placement and every directory row written moves its org to the feed's end, whatever
-- build wrote it. The trigger fires at commit, after every statement and lock of the
-- transaction, and its lock is held to the end: no transaction takes a seq while one
-- holding a lower seq is uncommitted, so a reader that has seen seq N has seen every commit
-- below N, and an aborted transaction leaves a gap readers skip.
CREATE OR REPLACE FUNCTION loom_router.org_feed_append() RETURNS trigger
    LANGUAGE plpgsql AS $$
BEGIN
    PERFORM pg_advisory_xact_lock(1819438950);  -- 0x6C726F66, "lrof": the feed's own key
    INSERT INTO loom_router.org_feed (org, seq)
        VALUES (NEW.org, nextval('loom_router.org_feed_seq'))
        ON CONFLICT (org) DO UPDATE SET seq = EXCLUDED.seq;
    RETURN NULL;
END;
$$;
DROP TRIGGER IF EXISTS placements_feed ON loom_router.placements;
CREATE CONSTRAINT TRIGGER placements_feed AFTER INSERT OR UPDATE ON loom_router.placements
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION loom_router.org_feed_append();
DROP TRIGGER IF EXISTS org_directory_feed ON loom_router.org_directory;
CREATE CONSTRAINT TRIGGER org_directory_feed AFTER INSERT OR UPDATE ON loom_router.org_directory
    DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION loom_router.org_feed_append();

-- The placements made before the trigger, so a cursor of 0 reads every placed org.
INSERT INTO loom_router.org_feed (org, seq)
    SELECT org, nextval('loom_router.org_feed_seq')
    FROM (SELECT org FROM loom_router.placements ORDER BY org) AS placed
    ON CONFLICT (org) DO NOTHING;

-- The case-variant read of a new name. Not unique: names placed before it may differ only
-- in case.
CREATE INDEX IF NOT EXISTS placements_by_lower_org ON loom_router.placements (lower(org));

-- The mutation generation the cell has read its feed to the end under. NULL until it
-- posts `reconciled`: until it equals mutation_generation the router writes no row of an
-- org placed on the cell and places no created org there.
ALTER TABLE loom_router.cells ADD COLUMN IF NOT EXISTS reconciled_generation uuid;
