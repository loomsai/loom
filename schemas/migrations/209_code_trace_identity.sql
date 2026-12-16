-- Who made a code call, on its trace row and its outcome row
-- (docs/architecture/agent-use-telemetry.md). The server stamps each value from the
-- request (server/code/app/call_identity.py), never from the body: `session_id` the
-- client's conversation id ('-' when it sent none), `client` the declared or derived
-- client id, `actor` the token's case-folded principal, `origin` who made the call
-- (`tool`, `hook`, `worker` or `unknown`). A build that predates this file names its
-- columns on insert, so its rows take the defaults: unattributed, no client, no actor.
--
-- The bloom indexes are for a read of one session's calls and a read of a caller's own
-- calls by `actor`. The user erasure's `(user_id OR actor)` match gets no help from them:
-- `user_id` has no index, so it reads the org's rows whole. They are metadata only: parts
-- written from here on carry them, and older parts age out under the 180-day TTL.
ALTER TABLE loom.code_search_trace
    ADD COLUMN IF NOT EXISTS `session_id` String DEFAULT '-',
    ADD COLUMN IF NOT EXISTS `client` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `actor` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `origin` LowCardinality(String) DEFAULT '';
ALTER TABLE loom.code_search_trace
    ADD INDEX IF NOT EXISTS session_bloom_idx session_id TYPE bloom_filter(0.01) GRANULARITY 1,
    ADD INDEX IF NOT EXISTS actor_bloom_idx actor TYPE bloom_filter(0.01) GRANULARITY 1;

-- The identity tuple and the caller on an outcome row: `agent` and `user_id` as the
-- request named them, the session, client and actor as on a trace row.
ALTER TABLE loom.code_search_outcome
    ADD COLUMN IF NOT EXISTS `agent` LowCardinality(String) DEFAULT '-',
    ADD COLUMN IF NOT EXISTS `user_id` String DEFAULT '-',
    ADD COLUMN IF NOT EXISTS `session_id` String DEFAULT '-',
    ADD COLUMN IF NOT EXISTS `client` LowCardinality(String) DEFAULT '',
    ADD COLUMN IF NOT EXISTS `actor` LowCardinality(String) DEFAULT '';
