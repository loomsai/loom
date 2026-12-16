-- The version a run's client named beside each key of `memories_used`, in the keys'
-- order: `run.complete` stores it from its `used_versions`, and `run.reliance` reads a
-- reported key as served at the revision relied on only where the run's read receipts
-- hold that version. 0 stands for a key the client named no version for. The list is
-- empty when the report named no version, and otherwise has one entry for each key.
-- It holds version numbers and no content.
ALTER TABLE loom.agent_runs
    ADD COLUMN IF NOT EXISTS `used_versions` Array(UInt64) DEFAULT [];
