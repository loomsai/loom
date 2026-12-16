-- The knowledge retention worker (`knowledge_pg_retention_sweep`) sweeps
-- loom.erased_documents in erasure order, every row deleted once its evidence hours
-- pass: vacuumed as a queue, by a fixed count of dead rows. No cost settings: it stays
-- in the shared autovacuum cost balance at the cell's rate.
ALTER TABLE loom.erased_documents
    SET (autovacuum_vacuum_scale_factor = 0, autovacuum_vacuum_threshold = 1000);
