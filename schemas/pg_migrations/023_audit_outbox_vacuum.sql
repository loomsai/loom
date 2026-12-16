-- loom.audit_outbox is a queue (a row per audit owed, deleted once published): vacuumed
-- by a fixed count of dead rows, not a fraction of a row estimate a burst inflated. No
-- cost settings: it stays in the shared autovacuum cost balance at the cell's rate.
ALTER TABLE loom.audit_outbox
    SET (autovacuum_vacuum_scale_factor = 0, autovacuum_vacuum_threshold = 1000);
