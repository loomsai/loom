-- The namespace a stored answer records (server/core/idempotency.py). For a call to an op
-- addressed by a row's id: the namespace its handler's check admitted the caller on as the
-- one that holds the row, or '-' where it admitted the caller on none. '' records none:
-- every other op's row, and a row written by a build that does not know the column. A
-- namespace's name, no content.
ALTER TABLE loom.idempotency ADD COLUMN IF NOT EXISTS row_namespace String DEFAULT '';
