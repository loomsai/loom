-- loom.operator_edges keeps one row per author of an edge.
--
-- The sort key gains `author`, so a second author's edge between the same two keys
-- is kept beside the first instead of replacing it at merge, and a tombstone
-- retracts its own author's row. Every reader treats an edge's author rows as one
-- edge. The columns, the partition, the index and the settings are unchanged;
-- `declared_at` and the deduplication window, each added by an ALTER, are restated,
-- since a rebuild carries no ALTER over.
--
-- A sort key is CREATE-only, so the table is rebuilt, not altered. On a database
-- whose operator_edges holds rows, run scripts/ops/table_rebuild.py --table
-- operator_edges before deploying this file; the runner then finds the target
-- layout and records the file. On chDB (Loom Lite) the boot copies the rows itself.
--
-- loom: rebuild-if-empty operator_edges

-- Under the old key a tombstone replaced the edge's row whoever wrote it, so a removal
-- retracted every author's link written before it. A link and a removal by two authors
-- that had not merged would read as two rows under the new key, the link live again:
-- this writes, for each author whose newest row is a live one older than the edge's
-- newest removal, a tombstone of that row one second before the removal. Under the old
-- key it is never an edge's newest row, so no read there changes; under the new key it
-- replaces its author's row as a newer version or, in the same second, as the later
-- insert. An author already holding a tombstone at that second is skipped, so a rerun
-- finds nothing left to write. As a statement before the target it is a step on the old
-- key, run where the rows are copied: by the rebuild tool before its copy, before its
-- swap and, reading the old table, after it, or by the chDB boot before its copy. It
-- reads only the edges that hold a tombstone.
INSERT INTO loom.operator_edges
    (org, namespace, from_key, to_key, relation, label, explanation, evidence, confidence,
     weight, author, run_id, created_at, tombstoned_at, declared_at)
SELECT org, namespace, from_key, to_key, relation, kept.1, kept.2, kept.3, kept.4, kept.5,
       author, kept.6, removed - INTERVAL 1 SECOND AS retracted, retracted, kept.7
FROM (
    SELECT org, namespace, from_key, to_key, relation, author, max(created_at) AS written,
           maxIf(created_at, tombstoned_at IS NOT NULL) AS unlinked,
           argMax((label, explanation, evidence, confidence, weight, run_id, declared_at,
                   tombstoned_at IS NULL), (created_at, tombstoned_at IS NULL)) AS kept
    FROM loom.operator_edges
    WHERE (org, namespace, from_key, to_key, relation) IN (
        SELECT org, namespace, from_key, to_key, relation FROM loom.operator_edges
        WHERE tombstoned_at IS NOT NULL
    )
    GROUP BY org, namespace, from_key, to_key, relation, author
) AS rows
INNER JOIN (
    SELECT org, namespace, from_key, to_key, relation, max(created_at) AS removed
    FROM loom.operator_edges
    WHERE tombstoned_at IS NOT NULL
    GROUP BY org, namespace, from_key, to_key, relation
) AS removals USING (org, namespace, from_key, to_key, relation)
WHERE kept.8 AND written < removed AND unlinked < retracted;

CREATE TABLE loom.operator_edges
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `from_key` String,
    `to_key` String,
    `relation` LowCardinality(String) DEFAULT '',
    `label` String DEFAULT '',
    `explanation` String DEFAULT '',
    `evidence` Array(String) DEFAULT [],
    `confidence` Float32 DEFAULT 1.,
    `weight` Float32 DEFAULT 1.,
    `author` LowCardinality(String) DEFAULT '',
    `run_id` String DEFAULT '-',
    `created_at` DateTime DEFAULT now(),
    `tombstoned_at` Nullable(DateTime),
    `declared_at` Nullable(DateTime64(6)) DEFAULT NULL,
    INDEX idx_operator_edges_to to_key TYPE bloom_filter GRANULARITY 4
)
ENGINE = ReplacingMergeTree(created_at)
PARTITION BY toYYYYMM(created_at)
ORDER BY (org, namespace, from_key, to_key, relation, author)
SETTINGS index_granularity = 8192, non_replicated_deduplication_window = 1000;
