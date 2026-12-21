-- The namespace a stored answer records (server/core/idempotency.py), as the ClickHouse
-- column of the same name does: for a call to an op addressed by a row's id, the namespace
-- its handler's check admitted the caller on as the one that holds the row, or '-' where
-- it admitted the caller on none. Null records none: every other op's row, a claim that
-- has no answer yet, and a row a build that does not know the column stored. A
-- namespace's name, no content. No default: adding it rewrites no row.
ALTER TABLE loom.idempotency ADD COLUMN IF NOT EXISTS row_namespace text;
