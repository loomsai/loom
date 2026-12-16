-- The blocking index of the alias map's resolver (docs/architecture/storage-layout.md):
-- each name it maps is filed under its blocking keys (server/memory/domain/
-- entity_blocking.py) before the name's map row lands, so the stored names a new name may
-- join are primary-key reads. `clen` (the length of the form a window key was cut from)
-- is in the sort key, so a window read is a range by length. Rows of one sort key are
-- identical, so no version: reads take DISTINCT and no FINAL. A key row is never deleted
-- by a write; a stale key only adds a candidate the gate then judges. No partition key:
-- org leads the sort key, and a partition per org would give every tenant parts that
-- never merge. No build before this one reads or writes the table.
CREATE TABLE IF NOT EXISTS loom.entity_name_keys
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `kind` LowCardinality(String),
    `key` String,
    `clen` UInt16,
    `name` String
)
ENGINE = ReplacingMergeTree
ORDER BY (org, namespace, kind, key, clen, name)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;
