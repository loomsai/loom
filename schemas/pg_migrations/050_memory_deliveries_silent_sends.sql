-- How many sends of a delivery as a suspect had no outcome while other inserts landed: a
-- lane isolates it at the third, so suspects that hang together still end up sent alone.
-- `loom deliveries release` sets it back to 0.
ALTER TABLE loom.memory_deliveries
    ADD COLUMN IF NOT EXISTS silent_sends smallint NOT NULL DEFAULT 0;
