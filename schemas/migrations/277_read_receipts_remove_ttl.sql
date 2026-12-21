-- loom.read_receipts' fixed 190-day TTL gives way to the retention pass's window
-- (`retention_read_receipts_days`, server/storage/retention_overrides.py), which also
-- covers loom.read_receipts_private. Until the first pass of the new build, receipts are
-- kept longer, never shorter.
--
-- Alone in its file, so the tolerance covers this statement only: rerun after it
-- succeeded, it fails with code 36 (the table has no TTL left to remove).
-- loom: tolerate-error 36
ALTER TABLE loom.read_receipts REMOVE TTL;
