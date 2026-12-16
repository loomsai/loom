-- Instance transfers (docs/operations/consolidation.md): a platform admin's export of
-- orgs into a stored bundle, an upload of a bundle another deployment exported, and an
-- import of a stored bundle, each run by the `instance_transfers` worker as the admin
-- who requested it.
--
-- One row per transfer version, read with FINAL. An export or an upload holds its
-- bundle, a tar of the bundle directory, in `loom.instance_transfer_parts` until
-- `expires_at`; an import names that transfer in `bundle_id` and keeps its map, its
-- plan's lines and digest, and its receipt in `result`. A bundle holds password hashes
-- and memory content, and a plan names subjects and keys: `loom.instance_transfer_orgs`
-- names each org a transfer's bundle, map or plan carries, and an erasure of the org drops
-- every transfer it names. Older builds do not read these tables.
CREATE TABLE IF NOT EXISTS loom.instance_transfers
(
    `id` String,
    `version` UInt64,
    `kind` LowCardinality(String),
    `status` LowCardinality(String),
    `requested_by` String,
    `orgs` Array(String) DEFAULT [],
    `namespaces` Array(String) DEFAULT [],
    `bundle_id` String DEFAULT '',
    `map_yaml` String DEFAULT '',
    `apply` Bool DEFAULT false,
    `expect_plan` String DEFAULT '',
    `parts` UInt32 DEFAULT 0,
    `size` UInt64 DEFAULT 0,
    `sha256` String DEFAULT '',
    `result` String DEFAULT '',
    `error` String DEFAULT '',
    `attempts` UInt8 DEFAULT 0,
    `created_at` DateTime64(3, 'UTC'),
    `updated_at` DateTime64(3, 'UTC'),
    `expires_at` DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree(version)
ORDER BY id
TTL toDateTime(expires_at) + INTERVAL 30 DAY
SETTINGS non_replicated_deduplication_window = 1000;

-- A stored bundle's bytes in order, at most 4 MiB a part. A retried part replaces its
-- copy.
CREATE TABLE IF NOT EXISTS loom.instance_transfer_parts
(
    `transfer_id` String,
    `seq` UInt32,
    `data` String,
    `expires_at` DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree
ORDER BY (transfer_id, seq)
TTL toDateTime(expires_at)
SETTINGS non_replicated_deduplication_window = 1000;

-- One row for each org a transfer's bundle, map or plan names, kept a day past its ledger
-- row (each table's TTL removes rows at its own merges): the erasure saga's census and
-- its `instance_transfers.drop` step find the transfer by its orgs here.
CREATE TABLE IF NOT EXISTS loom.instance_transfer_orgs
(
    `org` LowCardinality(String),
    `transfer_id` String,
    `expires_at` DateTime64(3, 'UTC')
)
ENGINE = ReplacingMergeTree
ORDER BY (org, transfer_id)
TTL toDateTime(expires_at) + INTERVAL 31 DAY
SETTINGS non_replicated_deduplication_window = 1000;
