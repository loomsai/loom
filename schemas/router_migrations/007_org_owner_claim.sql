-- An org's owner claim (docs/architecture/cells.md, "Owner claims"): the one-time secret
-- org.create and the self-service sign-up hand out, stored only as a hash, and when it
-- was redeemed. The hash covers a 32-byte key, the org and, for a self-service claim, the
-- verified email, so it cannot be tested against candidate emails: the directory still
-- holds no subject, email or memory content.
ALTER TABLE loom_router.org_directory ADD COLUMN IF NOT EXISTS owner_claim_sha256 bytea;
ALTER TABLE loom_router.org_directory ADD COLUMN IF NOT EXISTS owner_claim_expires_at timestamptz;
-- 0: no claim was ever issued (an org from before owner claims, backfill, configuration).
ALTER TABLE loom_router.org_directory ADD COLUMN IF NOT EXISTS owner_claim_version integer NOT NULL DEFAULT 0;
ALTER TABLE loom_router.org_directory ADD COLUMN IF NOT EXISTS claimed_at timestamptz;
