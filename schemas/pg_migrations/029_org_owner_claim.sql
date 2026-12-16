-- Owner claims (docs/architecture/cells.md, "Owner claims"): the org directory's claim
-- columns, which the org_directory_sync worker copies into loom.orgs, and the org admins a
-- redeemed claim made. A build of 028 reads neither.
ALTER TABLE loom.orgs ADD COLUMN IF NOT EXISTS owner_claim_sha256 bytea;
ALTER TABLE loom.orgs ADD COLUMN IF NOT EXISTS owner_claim_expires_at timestamptz;
ALTER TABLE loom.orgs ADD COLUMN IF NOT EXISTS owner_claim_version integer NOT NULL DEFAULT 0;
ALTER TABLE loom.orgs ADD COLUMN IF NOT EXISTS claimed_at timestamptz;

-- The subjects an owner claim made org admins of an org. Sign-in reads the live row of
-- (the token's org, its subject): a subject with one gets org_admin in place of writer.
-- Revoking a row also ends the subject's tokens issued before it. A revoked row is kept.
CREATE TABLE IF NOT EXISTS loom.org_admins (
    org text COLLATE "C" NOT NULL,
    subject text COLLATE "C" NOT NULL,
    granted_at timestamptz NOT NULL,
    revoked_at timestamptz,
    PRIMARY KEY (org, subject)
);
