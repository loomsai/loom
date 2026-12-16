-- Knowledge problem reports (docs/architecture/knowledge-reports.md).
--
-- One row per report version: submit writes version 1 and each disposition change the
-- next, read with FINAL. A report about a memory claim holds its key, version and
-- content hash; one about a document holds its source URI, revision and content hash,
-- and in `target_copy` the copy it was read in (empty for the namespace's own document,
-- else a mirrored copy's mirror and source id); a missing-knowledge report holds no
-- target. Each version carries the `actor` and `source_class` the server stamped on the
-- write that made it, and in `written_by` the person that token stands for, folded as
-- the reporter is, whom a user erasure matches (a service account's version names its
-- creator). `problem` and `suggested_correction` are the reporter's words, erased with
-- the reporter (user erasure) and the namespace; `reason`, and the `resolution_revision`
-- of a report with no target, are the words of the maintainer `reason_by` names, erased
-- with them. Nothing is copied from the target: evidence is references only (gap,
-- reflection and run ids). Older builds do not read this table.
CREATE TABLE IF NOT EXISTS loom.knowledge_reports
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `report_id` String,
    `version` UInt64,
    `kind` LowCardinality(String),
    `state` LowCardinality(String),
    `target_kind` LowCardinality(String) DEFAULT '',
    `target_key` String DEFAULT '',
    `target_version` UInt64 DEFAULT 0,
    `target_sha256` String DEFAULT '',
    `target_copy` String DEFAULT '',
    `problem` String,
    `suggested_correction` String DEFAULT '',
    `run_id` String DEFAULT '',
    `evidence` Array(String) DEFAULT [],
    `related` Array(String) DEFAULT [],
    `reporter` String,
    `assignee` String DEFAULT '',
    `reason` String DEFAULT '',
    `reason_by` String DEFAULT '',
    `resolution_revision` String DEFAULT '',
    `actor` String DEFAULT '',
    `written_by` String DEFAULT '',
    `source_class` LowCardinality(String) DEFAULT '',
    `created_at` DateTime64(3, 'UTC'),
    `updated_at` DateTime64(3, 'UTC') DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, report_id)
SETTINGS non_replicated_deduplication_window = 1000;
