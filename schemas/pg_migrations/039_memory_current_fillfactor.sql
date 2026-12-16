-- A revision, a scrub or a delete of a head writes the head's new version: fillfactor 80
-- leaves room on each page for it, so the update can stay on the head's page. It applies to
-- pages written after this file runs, with no rewrite; its lock blocks no read or write.
ALTER TABLE loom.memory_current SET (fillfactor = 80);
