-- The prompt each client-posted turn answered, and its reasoning tokens.
--  * `prompt_id`: the id the client's Loom calls of the same turn declare
--    (X-Loom-Prompt-Id), '' when the turn declared none or a malformed one, so the turn
--    joins `cost.summary` grouped by `prompt_id`.
--  * `reasoning_tokens`: the share of `output_tokens` the provider reported as reasoning;
--    already inside `output_tokens`, so `cost_usd` does not change.
-- A row written without these columns reads '' and 0. The sort key is unchanged: a turn
-- re-sent with the same message id replaces its row.
ALTER TABLE loom.agent_turn_usage
    ADD COLUMN IF NOT EXISTS `prompt_id` String DEFAULT '' AFTER `turn_at`,
    ADD COLUMN IF NOT EXISTS `reasoning_tokens` UInt32 DEFAULT 0 AFTER `prompt_id`;
