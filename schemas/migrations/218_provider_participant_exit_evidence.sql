-- A participant retired from the host's PID namespace after its container was removed
-- keeps that census beside its unchanged `host_proof` certificate: the boot, the run's
-- PID namespace and how many processes the census read, none in that namespace or one
-- nested under it (`server/core/provider_process.py`, `CENSUS`). Empty on every other
-- row, and to a reader that does not know the column, so a mixed-version reader still
-- recognizes the certified retirement by `host_proof` alone.
ALTER TABLE loom._provider_participants
    ADD COLUMN IF NOT EXISTS `exit_evidence` String DEFAULT '';
