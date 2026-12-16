-- Results of a regression suite's cases for one exact content of a memory key
-- (docs/architecture/regression-suites.md, `knowledge.suites.submit_results`).
--
-- loom.knowledge_suite_results: one row per result set. A runner outside Loom runs
-- every case of a suite's current revision with a candidate content and, in the same
-- run, on the published state, and records the outcomes here. A row is only inserted
-- and names every case of its revision once, so the state of a key's content is read
-- from one row's counts. The three arrays are parallel, in case id order. The table
-- holds no case text; `config` values are free text the runner wrote. A read names one
-- memory key, the head of the sort key. Rows leave with their namespace's erasure. A
-- build that predates this table never reads it.
CREATE TABLE IF NOT EXISTS loom.knowledge_suite_results
(
    `org` LowCardinality(String),
    `namespace` String,
    `suite` String,
    -- The memory key the results are about, and the hash of the content that was run.
    `memory_key` String,
    `content_sha256` String,
    -- The suite revision whose cases were run.
    `suite_revision` UInt32,
    `case_ids` Array(String),
    -- Each case's outcome with the candidate content: 'pass', 'fail' or 'unavailable'.
    `candidate` Array(LowCardinality(String)),
    -- Each case's outcome on the published state in the same run; '' when not sent.
    `baseline` Array(LowCardinality(String)),
    -- What produced the outcomes: the model, the grader, the trial rule.
    `config` Map(LowCardinality(String), String),
    -- The actor that recorded the set, from its token.
    `runner` String,
    `recorded_at` DateTime64(3, 'UTC')
)
ENGINE = MergeTree
ORDER BY (org, namespace, memory_key, suite, recorded_at)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;
