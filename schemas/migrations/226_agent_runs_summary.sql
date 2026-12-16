-- A run's change summary (`done`, `dropped`) and the acceptance requirements its caller
-- gave it at run.begin, both JSON: `run.complete` stores the summary, or a session brief
-- saved under the run fills one the run lacks, and `run.begin` stores the requirements.
-- Old rows read '' and '[]'. An older build that writes a run's row again stores neither.
ALTER TABLE loom.agent_runs
    ADD COLUMN IF NOT EXISTS `summary` String DEFAULT '' CODEC(ZSTD(3)),
    ADD COLUMN IF NOT EXISTS `requirements` String DEFAULT '[]' CODEC(ZSTD(3));
