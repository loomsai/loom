-- Named sets of code namespaces of one org (code.repo_group.set): one row per (org, group),
-- `members` in the order the maintainer gave them. A delete writes `is_deleted = 1` with a
-- higher version. `version` is server microseconds, max(now, stored + 1), so a later write
-- always wins and a JavaScript client reads it exactly (below 2^53). No `namespace` column:
-- a namespace retire (code_tables_keyed_by_namespace) must not purge a group that names it;
-- readers skip members that are no longer indexed.
-- No memory content: group names, member namespaces and a short description. Who changed a
-- group is in loom.audit_log, so no column holds a user identifier.
-- No build before this one reads or writes the table.
CREATE TABLE IF NOT EXISTS loom.code_repo_groups
(
    `org` LowCardinality(String),
    `repo_group` String,
    `members` Array(String),
    `description` String DEFAULT '',
    `created_at` DateTime64(3) DEFAULT now64(3),
    `updated_at` DateTime64(3) DEFAULT now64(3),
    `is_deleted` UInt8 DEFAULT 0,
    `version` UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, repo_group)
SETTINGS non_replicated_deduplication_window = 1000;
