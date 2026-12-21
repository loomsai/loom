-- An org's own SCIM tokens (docs/architecture/security.md, "An org's own SCIM token"),
-- issued and revoked by the org's admin with org.scim.issue and org.scim.revoke
-- (server/auth/org_scim_tokens.py). A token is stored only as the SHA-256 of its text,
-- shown once at its issue; a SCIM request on the org's host reads its row, so a revoked
-- token stops at once. A revoked row is kept, as a revoked grant is. The key leads with
-- org, the order an org's deletion walks it in. No foreign key to loom.orgs: a deployment
-- with no router writes no loom.orgs row.
CREATE TABLE IF NOT EXISTS loom.org_scim_tokens (
    org text COLLATE "C" NOT NULL,
    token_hash text COLLATE "C" NOT NULL,
    created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    revoked_at timestamptz,
    PRIMARY KEY (org, token_hash)
);

-- The orgs that hold a live token, which each process reads whole and keeps for at most
-- LOOM_ORG_IDENTITY_CACHE_S: an org's own sign-in connection serves on a cell that requires
-- SCIM provisioning only for these.
CREATE INDEX IF NOT EXISTS org_scim_tokens_live ON loom.org_scim_tokens (org)
WHERE revoked_at IS NULL;

-- A deactivation by an org's token revokes the subject in that org alone, under a kind of
-- its own keyed '<org>/<subject>', which the token check compares with the token's org.
ALTER TABLE loom.revoked_tokens DROP CONSTRAINT IF EXISTS revoked_tokens_kind_check;
ALTER TABLE loom.revoked_tokens ADD CONSTRAINT revoked_tokens_kind_check
    CHECK (kind IN ('subject_or_jti', 'cutoff', 'scim', 'org_admin', 'org_scim'));
