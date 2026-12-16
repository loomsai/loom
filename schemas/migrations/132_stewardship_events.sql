-- Who answers for a shared memory, and each review of it: one appended row per act.
--
-- The newest `assign` row of a target is its steward and review interval; the newest
-- `review` row is its last review, bound to the content hash the reviewer read. State
-- (due, overdue, changed since review) is derived on each read and never stored, so no
-- row is updated outside erasure and no read needs FINAL.
--
-- A target is a row the namespace shares, so the table has no user_id or session_id.
-- `steward` and `actor` stay out of the sort key: a user's erasure updates them in
-- place, and a key column takes no ALTER UPDATE. No TTL: a record a person made is
-- kept until it is erased.
--
-- Old builds neither read nor write the table. The server writes it only once every
-- live replica runs this migration, because an older replica's erasure has no step
-- for it.

CREATE TABLE IF NOT EXISTS loom.stewardship_events
(
    org               LowCardinality(String),
    namespace         LowCardinality(String),
    target_kind       LowCardinality(String),       -- 'memory' | 'namespace' (the fallback steward)
    target_key        String,                       -- the memory key; '' for the namespace row
    agent             LowCardinality(String) DEFAULT '-',  -- the memory row's agent; '-' otherwise
    at                DateTime64(3, 'UTC'),         -- orders one target's rows of one event
    event             LowCardinality(String),       -- 'assign' | 'review'
    steward           String DEFAULT '',            -- assign: an account's subject or 'group:<id>'; '' = nobody
    review_every_days UInt16 DEFAULT 0,             -- assign: 0 = not under stewardship
    result            Enum8('' = 0, 'confirmed' = 1, 'correction_requested' = 2, 'needs_evidence' = 3),
    sha256            String DEFAULT '',            -- review: the content hash the reviewer read
    target_version    UInt64 DEFAULT 0,             -- review: the version that holds the reviewed content
    actor             String                        -- who assigned or reviewed; '<erased>' after a user erasure
)
ENGINE = MergeTree
ORDER BY (org, namespace, target_kind, target_key, agent, at)
SETTINGS non_replicated_deduplication_window = 1000;
