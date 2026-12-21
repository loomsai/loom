-- An org issuer's required claim conditions: claim name -> the value its tokens must carry
-- (exact, or a prefix when it ends in `*`). '{}' keeps the issuer's tokens as before. A
-- previous build does not read the column; org.issuers.set writes a non-empty value only
-- once every live process runs the build that enforces it (ISSUER_CONDITIONS_MIGRATION in
-- server/auth/org_issuers.py).
ALTER TABLE loom.org_token_issuers
    ADD COLUMN IF NOT EXISTS required_claims jsonb NOT NULL DEFAULT '{}'::jsonb;
