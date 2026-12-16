-- When a platform admin suspended an org (docs/architecture/cells.md, "Suspending an org"):
-- set by org.update's move to `suspended`, cleared by its move back to `active`. NULL for
-- an active org.
ALTER TABLE loom_router.org_directory ADD COLUMN IF NOT EXISTS suspended_at timestamptz;
