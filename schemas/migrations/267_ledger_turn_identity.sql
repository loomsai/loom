-- The turn each op ledger row served, and each model's share of its spend.
--  * `prompt_id` and `tool_call_id`: the ids the caller declared for its prompt and its
--    tool call (the X-Loom-Prompt-Id and X-Loom-Tool-Call-Id headers, or MCP's
--    `_meta.loom`), '' when it declared none or a malformed one.
--  * `bot` and `audience`: the bot the call ran as and the principal its answer
--    reached, '' when unrecorded.
--  * `unpriced_calls`: model calls of a model the price table has no entry for.
--  * `cost_by_model`: one entry per model the op called, at most 8 (the rest fold into
--    `(other)`). `kind` is `llm` or `embedding`; `input` is the uncached prompt, or the
--    tokens embedded, so `input + cache_read + cache_write` is the prompt with each token
--    counted once; the entries' `cost` sums to `upstream_cost_usd`.
-- A row written without these columns reads '', 0 and [] and keeps its booking under
-- `model`. The indexes are not materialized, since that would be a mutation over every
-- part: the parts written before them read in full.
ALTER TABLE loom.agent_events
    ADD COLUMN IF NOT EXISTS `prompt_id` String DEFAULT '' AFTER `run_id`,
    ADD COLUMN IF NOT EXISTS `tool_call_id` String DEFAULT '' AFTER `prompt_id`,
    ADD COLUMN IF NOT EXISTS `bot` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `audience` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `unpriced_calls` UInt16 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `cost_by_model` Array(Tuple(
        model LowCardinality(String),
        kind LowCardinality(String),
        calls UInt16,
        input UInt32,
        cache_read UInt32,
        cache_write UInt32,
        output UInt32,
        cost Decimal(18, 6),
        unpriced UInt16)) DEFAULT [];
-- A turn's rows inside an org's window, as run_id_bloom_idx finds a run's.
ALTER TABLE loom.agent_events
    ADD INDEX IF NOT EXISTS prompt_id_bloom_idx prompt_id TYPE bloom_filter(0.01) GRANULARITY 1;
-- Unpriced calls are rare: a count of them skips every granule that holds none.
ALTER TABLE loom.agent_events
    ADD INDEX IF NOT EXISTS unpriced_calls_idx unpriced_calls TYPE minmax GRANULARITY 1;
ALTER TABLE loom.agent_events_private
    ADD COLUMN IF NOT EXISTS `prompt_id` String DEFAULT '' AFTER `run_id`,
    ADD COLUMN IF NOT EXISTS `tool_call_id` String DEFAULT '' AFTER `prompt_id`,
    ADD COLUMN IF NOT EXISTS `bot` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `audience` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `unpriced_calls` UInt16 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS `cost_by_model` Array(Tuple(
        model LowCardinality(String),
        kind LowCardinality(String),
        calls UInt16,
        input UInt32,
        cache_read UInt32,
        cache_write UInt32,
        output UInt32,
        cost Decimal(18, 6),
        unpriced UInt16)) DEFAULT [];
ALTER TABLE loom.agent_events_private
    ADD INDEX IF NOT EXISTS prompt_id_bloom_idx prompt_id TYPE bloom_filter(0.01) GRANULARITY 1;
ALTER TABLE loom.agent_events_private
    ADD INDEX IF NOT EXISTS unpriced_calls_idx unpriced_calls TYPE minmax GRANULARITY 1;
