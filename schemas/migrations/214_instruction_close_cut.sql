-- The instructions plan's close cut (memory.instructions_plan's `close` tier) and the two
-- rule-pair percentiles it is derived from, per namespace calibration
-- (server/memory/app/embedder_calibration.py). A row written before these columns, or by a
-- build that predates them, reads 0: the plan then compares with the conflict gate.
ALTER TABLE loom.namespace_calibration_result
    ADD COLUMN IF NOT EXISTS `rule_paraphrase_p10` Float32 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `rule_distractor_p90` Float32 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `instruction_close_threshold` Float32 DEFAULT 0;
