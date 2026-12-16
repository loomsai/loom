-- One row per review action on a decision row: a person's (or process's) confirm,
-- correct, reject or withdraw, the records memory.verify and stewardship.review map to
-- (confirm, process_checked, cleared, needs_evidence), and the upgrade's confirm records
-- for attestations no record explains (made before this table existed, restored, or
-- written by a build without it). Append-only: a row is never rewritten, only scrubbed by
-- a user erasure (actor, reason, note) or deleted with its decision. No decision text: a
-- correction names the fields it changed, and their values are the decision's own
-- versions (loom.memory_versions, by sha256_before and sha256_after), which redaction,
-- retention and memory.delete govern. Every read folds the rows of one decision
-- (review_state.derive_confirmation); loom.memory.verified_by is a projection of them.
-- Keyed by the decision's memory_id, so the rows of a page of decisions are one prefix
-- read. No build before this one reads or writes the table.
CREATE TABLE IF NOT EXISTS loom.decision_reviews
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `memory_id` UUID,
    -- the action's time, strictly increasing per memory_id (review_state.next_at)
    `at` DateTime64(3, 'UTC'),
    -- uuid4 hex; an upgrade record's is review_state.upgrade_review_id
    `review_id` String,
    -- the decision row's identity tuple (an extractor row: loom-decisions, -, -)
    `agent` LowCardinality(String),
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `memory_key` String,
    -- confirm | correct | reject | withdraw | cleared | process_checked | needs_evidence
    `action` LowCardinality(String),
    -- decision.review | memory.verify | stewardship.review | upgrade
    `via` LowCardinality(String),
    -- human:<subject> or process:<subject>, case-folded; <erased> after a user erasure
    `actor` String,
    -- 1 when the reviewer's verified email was on the item's participant list
    `participant` UInt8 DEFAULT 0,
    -- the content hash acted on, and the one after; equal except for a correction
    `sha256_before` String DEFAULT '',
    `sha256_after` String DEFAULT '',
    -- correct: the names of the changed fields (outcome, reasoning, alternatives), never
    -- values; withdraw: ['as_admin'] for a namespace admin's undo of another's reject
    `fields` Array(LowCardinality(String)) DEFAULT [],
    -- reject only, at most 500 characters, served to writers only
    `reason` String DEFAULT '',
    -- at most 500 characters, served to writers only
    `note` String DEFAULT '',
    -- withdraw only: the review_id it undoes
    `withdraws` String DEFAULT '',
    -- The reconcile leg reads the records written since its cursor (`at >= since`); `at`
    -- is the fourth sort-key column, so without this index every pass reads the org's
    -- whole prefix. Declared here: adding it later needs a MATERIALIZE INDEX mutation.
    INDEX idx_at_minmax at TYPE minmax GRANULARITY 1
)
ENGINE = MergeTree
ORDER BY (org, namespace, memory_id, at)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;
