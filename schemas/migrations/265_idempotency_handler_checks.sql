-- The checks a stored answer records (server/core/idempotency.py): each namespace the
-- call's handler was admitted on, beside the one the role gate checked, with the name of
-- the highest role it was admitted at. The empty map records none: a call whose handler
-- checked no other namespace, and a row written by a build that does not know the column.
-- Namespace names and role names, no content.
ALTER TABLE loom.idempotency
    ADD COLUMN IF NOT EXISTS handler_checks Map(String, LowCardinality(String));
