-- The contract facts of a code namespace's files: HTTP client calls, IDL definitions and
-- references, and package exports and imports (CONTRACT_FACET_KINDS in
-- server/code/domain/contracts.py), the keys that tie a call in one repository to what
-- another one defines or publishes.
--
-- A table of its own rather than more kinds in loom.code_test_facets: no earlier build
-- reads or writes it, so no reader of the test facets sees a contract kind
-- (docs/architecture/rolling-upgrades.md). The columns are those of code_test_facets: one
-- row per (path, facet_kind, name, ordinal), key-diffed per file, a vanished key
-- tombstoned, read with FINAL. A file deleted or renamed away has every row tombstoned
-- with it. The sort key leads with (facet_kind, name), so a match by key is a primary-key
-- read; a read by path rides the path bloom filter. Index-derived names and paths, no
-- memory content: code_index.purge deletes the rows with the namespace.
CREATE TABLE IF NOT EXISTS loom.code_contract_facets
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `facet_kind` LowCardinality(String),
    `name` String,
    `path` String,
    `ordinal` UInt16 DEFAULT 0,
    `line` UInt32 DEFAULT 0,
    `confidence` Float32 DEFAULT 1,
    `indexed_commit` FixedString(40) DEFAULT '',
    `tombstoned_at` Nullable(DateTime) DEFAULT NULL,
    `created_at` DateTime DEFAULT now(),
    `version` UInt64 DEFAULT toUInt64(toUnixTimestamp64Nano(now64(9))),
    INDEX idx_code_contract_facets_path path TYPE bloom_filter(0.01) GRANULARITY 1
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, facet_kind, name, path, ordinal)
SETTINGS index_granularity = 1024, non_replicated_deduplication_window = 1000;
