-- With no router, an org's state (`active` or `suspended`) and when it was suspended
-- (docs/architecture/cells.md, "Suspending an org").
ALTER TABLE loom.org_directory
    ADD COLUMN IF NOT EXISTS state LowCardinality(String) DEFAULT 'active',
    ADD COLUMN IF NOT EXISTS suspended_at Nullable(DateTime64(3));
