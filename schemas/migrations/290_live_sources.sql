-- loom.live_sources: one row per version of a live source, a governed upstream an agent
-- reads at request time (docs/guides/live-clickhouse-registration.md). Connection
-- settings, a sealed credential and the target's schema description; no memory content.
-- Written only once every live replica runs this migration (registrations.require_fleet),
-- so every build that runs a namespace erasure knows the table.
CREATE TABLE IF NOT EXISTS loom.live_sources
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    -- [a-z][a-z0-9_-]{1,63}; `composite` is reserved.
    `source_name` String,
    -- Past the newest row of the key, under the namespace's registration claim.
    `version` UInt64,
    `deleted` UInt8 DEFAULT 0,
    -- Stable across the versions of one registration; audit rows and receipts name it.
    `source_id` String,
    -- clickhouse | mapped | promql | postgres
    `engine` LowCardinality(String),
    -- service | connected | obo | none
    `credential_mode` LowCardinality(String),
    `host` String DEFAULT '',
    `port` UInt16 DEFAULT 0,
    `secure` UInt8 DEFAULT 1,
    `database` String DEFAULT '',
    -- Shown to namespace admins only.
    `login` String DEFAULT '',
    -- Sealed at rest; never returned.
    `credential_enc` String DEFAULT '',
    -- Raised by each re-add, rotate and spec activation.
    `generation` UInt32 DEFAULT 0,
    -- Other hosts a cancel may reach, vetted like `host`.
    `replica_hosts` Array(String) DEFAULT [],
    -- The tables and views the registration may read.
    `objects` Array(String) DEFAULT [],
    -- Per object: columns, types, comments and keys, as the checks read them.
    `objects_json` String DEFAULT '[]',
    -- Objects an admin attests no row policy restricts.
    `attested_objects` Array(String) DEFAULT [],
    -- Low-cardinality columns whose values the source's cards list.
    `value_columns` Array(String) DEFAULT [],
    `ad_hoc_sql` UInt8 DEFAULT 0,
    `ad_hoc_sql_by` String DEFAULT '',
    `cluster_reads` UInt8 DEFAULT 0,
    -- {object: column} a statement over the object must filter on.
    `required_filters_json` String DEFAULT '{}',
    -- The registration's limits; a spec may only narrow them.
    `limits_json` String DEFAULT '{}',
    -- The engine's own options.
    `engine_json` String DEFAULT '{}',
    `active_spec` String DEFAULT '',
    `pending_spec` String DEFAULT '',
    -- pending | ready | refused
    `check_state` LowCardinality(String) DEFAULT 'pending',
    `checked_at` DateTime64(3) DEFAULT toDateTime64(0, 3),
    -- The last check with every item passing.
    `check_ok_at` DateTime64(3) DEFAULT toDateTime64(0, 3),
    -- [{item, code, ok, ...}]: fixed codes and sentences, no text of the target.
    `check_items` String DEFAULT '[]',
    -- The target's version.
    `server_version` String DEFAULT '',
    `agent` String DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',
    `source_class` LowCardinality(String) DEFAULT 'asserted',
    `created_at` DateTime64(3) DEFAULT now64(3),
    `updated_at` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, source_name)
SETTINGS non_replicated_deduplication_window = 1000;

-- loom.live_specs: one row per operation of a live source's spec, by the spec's digest,
-- and a header row (`operation` = '') holding the spec's card text. Admin-written card
-- text and golden parameters; deleted with the source's namespace.
CREATE TABLE IF NOT EXISTS loom.live_specs
(
    `org` LowCardinality(String),
    `namespace` LowCardinality(String),
    `source_name` String,
    -- sha256 hex of the canonical spec JSON.
    `spec_digest` String,
    -- The operation's id; '' for the header row.
    `operation` String,
    `version` UInt64,
    `deleted` UInt8 DEFAULT 0,
    -- pending | active | retired
    `state` LowCardinality(String),
    -- The canonical operation JSON.
    `definition` String,
    `title` String DEFAULT '',
    `description` String DEFAULT '',
    `tags` Array(String) DEFAULT [],
    -- ok | failing | unknown
    `probe_state` LowCardinality(String) DEFAULT 'unknown',
    `probed_at` DateTime64(3) DEFAULT toDateTime64(0, 3),
    `probe_reason` LowCardinality(String) DEFAULT '',
    -- Failing probes in a row.
    `consecutive_failures` UInt16 DEFAULT 0,
    `set_by` String DEFAULT '',
    `approved_by` String DEFAULT '',
    `approved_at` DateTime64(3) DEFAULT toDateTime64(0, 3),
    `agent` String DEFAULT '-',
    `user_id` String DEFAULT '-',
    `session_id` String DEFAULT '-',
    `actor` String DEFAULT '',
    `source_class` LowCardinality(String) DEFAULT 'asserted',
    `updated_at` DateTime64(3) DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(version)
ORDER BY (org, namespace, source_name, spec_digest, operation)
SETTINGS non_replicated_deduplication_window = 1000;
