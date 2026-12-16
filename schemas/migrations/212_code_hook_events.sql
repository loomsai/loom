-- One row per local read or search a coding agent's code hook checked, posted through
-- `code.hook_events` (docs/architecture/agent-use-telemetry.md): what the hook decided,
-- why, and what the agent did after an answer. Never file content: a repository-relative
-- path and line span, and a search pattern the hook redacted (a digest on a restricted
-- namespace). The server stamps `actor` from the token and `client` from the request.
--
-- A hook re-posts a batch whose reply it lost unchanged, under the same
-- insert_deduplication_token, so insert dedup drops it within the last 1,000 blocks;
-- older duplicates agree on every column but `ingested_at` and collapse on merge or
-- under FINAL. The dedup key holds `ts`, so both copies land in one monthly partition.
-- The bloom indexes are for a read of one session's events and a read of a caller's own
-- events by `actor`; the user erasure's `(user_id OR actor)` match reads the org's rows
-- whole, as on the trace table.
-- No earlier build inserts into the table or serves a read of it; its namespace purge
-- finds the table by its org and namespace columns and deletes a namespace's rows.
CREATE TABLE IF NOT EXISTS loom.code_hook_events
(
    `ts` DateTime64(3),                                -- when the hook judged the call (client clock, bounded on ingest)
    `ingested_at` DateTime DEFAULT now(),
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String,
    `client` LowCardinality(String),                   -- a hook client id, or 'unknown'
    `actor` LowCardinality(String) DEFAULT '',         -- label_actor(): the token's principal, case-folded
    `event_id` FixedString(20),                        -- 12 hex digits of ms, then 8 random hex digits, from the hook
    `tool` LowCardinality(String),                     -- the client's tool name; a shell call names its program (Bash:cat)
    `path` String DEFAULT '',                          -- repository-relative; a digest on a restricted namespace
    `start_line` UInt32 DEFAULT 0,
    `end_line` UInt32 DEFAULT 0,
    `pattern` String DEFAULT '',                       -- redacted by the hook, at most 256 characters; a digest when it reads as a secret or the namespace is restricted
    `decision` Enum8('answered' = 1, 'ran_locally' = 2, 'no_full_answer' = 3, 'observed' = 4),
    `reason` LowCardinality(String) DEFAULT '',
    `tokens` UInt32 DEFAULT 0,                         -- estimated tokens of the local result: replaced (answered) or read (ran_locally)
    `answer_tokens` UInt32 DEFAULT 0,                  -- estimated tokens of the refusal text (answered)
    `answer_op` LowCardinality(String) DEFAULT '',     -- the code op that produced the answer
    `answer_tool` LowCardinality(String) DEFAULT '',   -- the op the answer told the agent to call next ('' for none)
    `as_of_commit` String DEFAULT '',
    `base_commit` String DEFAULT '',
    `follows_event` String DEFAULT '',                 -- event_id of the hook answer this call follows up
    `follows_trace` String DEFAULT '',                 -- trace_run_id of the MCP answer this call follows up
    `follow` Enum8('none' = 0, 'followed' = 1, 'worked_around' = 2, 're_ran' = 3, 'fell_back' = 4) DEFAULT 'none', -- fell_back only with follows_trace
    `trace_run_id` String DEFAULT '',                  -- the answer op's trace (answered)
    `redacted` UInt8 DEFAULT 0,
    `hook_version` LowCardinality(String) DEFAULT '',
    INDEX session_bloom_idx session_id TYPE bloom_filter(0.01) GRANULARITY 1,
    INDEX actor_bloom_idx actor TYPE bloom_filter(0.01) GRANULARITY 1
)
ENGINE = ReplacingMergeTree
PARTITION BY toYYYYMM(ts)
ORDER BY (org, namespace, ts, session_id, event_id)
TTL toDateTime(ts) + toIntervalDay(180)
SETTINGS non_replicated_deduplication_window = 1000, ttl_only_drop_parts = 1;
