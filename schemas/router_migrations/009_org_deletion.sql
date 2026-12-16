-- An org's deletion (docs/architecture/cells.md, "Deleting an org"): when org.delete moved
-- the org to `deleting`, and when its cell's deletion job posted it `deleted`. NULL until
-- then.
ALTER TABLE loom_router.org_directory ADD COLUMN IF NOT EXISTS deleting_at timestamptz;
ALTER TABLE loom_router.org_directory ADD COLUMN IF NOT EXISTS deleted_at timestamptz;
