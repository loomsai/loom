-- Identity decisions a person made about stored entity names (docs/architecture/
-- storage-layout.md): `same`, `different` and `not_entity`, plus two kinds no read
-- applies: `upgrade_separated` (a pair the one-time pass separated) and `pass_summary`
-- (one namespace's pass counts, name ''). One row per name a decision names, so a read
-- by name is a primary-key read; a revoke inserts a new version of each row, and a user
-- erasure rewrites actor and words in place. No partition key: org leads the sort key,
-- and a partition per org would give every tenant parts that never merge. No TTL:
-- decisions are namespace policy. No build before this one reads or writes the table.
CREATE TABLE IF NOT EXISTS loom.entity_decisions
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `name` String,
    `decision_id` UUID,
    `kind` Enum8('same' = 1, 'different' = 2, 'not_entity' = 3, 'upgrade_separated' = 4,
                 'pass_summary' = 5),
    `entity` String,
    `other` String DEFAULT '',
    `keep` String DEFAULT '',
    `reason` String DEFAULT '',
    `gate_reason` LowCardinality(String) DEFAULT '',
    `agent` LowCardinality(String) DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',                     -- case-folded, as label_actor stamps it
    `source_class` LowCardinality(String) DEFAULT '',
    `decided_at` DateTime64(3),
    `revoked_at` Nullable(DateTime64(3)) DEFAULT NULL,
    `revoked_by` String DEFAULT '',                -- case-folded, as actor
    `revoke_reason` String DEFAULT '',
    `version` UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, name, decision_id)
SETTINGS index_granularity = 256, non_replicated_deduplication_window = 1000;

-- The alias map read by canonical: a head's members, for expansion both ways. The two
-- settings come first, as in 180_memory_versions_by_key.sql: a ReplacingMergeTree refuses
-- a projection without `deduplicate_merge_projection_mode`, and a delete on a table with
-- a projection needs `lightweight_mutation_projection_mode`; `rebuild` keeps the
-- projection equal to the rows a merge or a delete leaves. A build before this one writes
-- map rows as it did, and ClickHouse fills the projection of each part it inserts.
ALTER TABLE loom.entity_canonical_map
    MODIFY SETTING deduplicate_merge_projection_mode = 'rebuild',
                   lightweight_mutation_projection_mode = 'rebuild';

ALTER TABLE loom.entity_canonical_map ADD PROJECTION IF NOT EXISTS by_canonical
(
    SELECT org, namespace, canonical_text, mention_text, tombstoned_at, version
    ORDER BY org, namespace, canonical_text, mention_text
);

-- MATERIALIZE writes the projection into the parts stored before this file; until it
-- finishes, a read by canonical reads those parts by their own order, which answers the
-- same rows more slowly. Every statement can run again.
ALTER TABLE loom.entity_canonical_map MATERIALIZE PROJECTION by_canonical;
