-- The checks a stored answer records (server/core/idempotency.py), as the ClickHouse
-- column of the same name does: an object of each namespace the call's handler was
-- admitted on, beside the one the role gate checked, to the name of the highest role it
-- was admitted at. Null records none: a call whose handler checked no other namespace, a
-- claim that has no answer yet, and a row a build that does not know the column stored.
-- Namespace names and role names, no content. No default: adding it rewrites no row.
ALTER TABLE loom.idempotency ADD COLUMN IF NOT EXISTS handler_checks jsonb;
