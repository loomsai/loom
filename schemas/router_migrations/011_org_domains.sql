-- Mail domains an org verified (docs/architecture/cells.md, "Platform sign-in"): under
-- oidc_jit_org_mode=personal a first platform sign-in whose email is at one joins its org,
-- where the deployment's IdP is trusted for the domain. One org holds a domain, by the
-- primary key. Only the router writes it, through the org's own cell's identity routes;
-- the org's deleted post deletes its rows. Placements are never deleted, so the reference
-- holds.
CREATE TABLE IF NOT EXISTS loom_router.org_domains (
    -- Normalized: lowercase, the IDNA A-label, no trailing dot (server/core/mail_domains.py).
    domain text COLLATE "C" PRIMARY KEY,
    org text COLLATE "C" NOT NULL REFERENCES loom_router.placements (org),
    -- The last verify that found the org's TXT challenge published.
    verified_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX IF NOT EXISTS org_domains_by_org ON loom_router.org_domains (org);
