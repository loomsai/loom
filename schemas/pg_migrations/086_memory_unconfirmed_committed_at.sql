-- The commit time of the revision a delivery's marker names (`seq`), which names the
-- partition of its journal row: a search's gap read and the marker's deletion find the
-- revision in the journal by it. None for a direct write's marker.
ALTER TABLE loom.memory_unconfirmed ADD COLUMN IF NOT EXISTS committed_at timestamptz;
