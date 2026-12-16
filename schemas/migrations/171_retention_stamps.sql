-- Each row of a table under namespace retention carries the retention that applies to it,
-- stamped at write from its namespace (`retention_days`, `warm_days`) and from its org's
-- default (`org_retention_days`): `server/identity/app/retention_stamp.py` fills them in
-- `ch.insert`. The table TTLs still dispatch on (org, namespace) in this release; the
-- stamps let a later one read the row's own value under a clause of fixed size
-- (docs/architecture/clickhouse.md, "Retention stamps").
ALTER TABLE loom.agent_events
    ADD COLUMN IF NOT EXISTS retention_days UInt16 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS org_retention_days UInt16 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS warm_days UInt16 DEFAULT 0;
ALTER TABLE loom.agent_events_private
    ADD COLUMN IF NOT EXISTS retention_days UInt16 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS org_retention_days UInt16 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS warm_days UInt16 DEFAULT 0;
ALTER TABLE loom.memory
    ADD COLUMN IF NOT EXISTS retention_days UInt16 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS org_retention_days UInt16 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS warm_days UInt16 DEFAULT 0;
ALTER TABLE loom.memory_versions
    ADD COLUMN IF NOT EXISTS retention_days UInt16 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS org_retention_days UInt16 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS warm_days UInt16 DEFAULT 0;
ALTER TABLE loom.memory_embeddings
    ADD COLUMN IF NOT EXISTS retention_days UInt16 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS org_retention_days UInt16 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS warm_days UInt16 DEFAULT 0;
ALTER TABLE loom.conversations
    ADD COLUMN IF NOT EXISTS retention_days UInt16 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS org_retention_days UInt16 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS warm_days UInt16 DEFAULT 0;
ALTER TABLE loom.chunks
    ADD COLUMN IF NOT EXISTS retention_days UInt16 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS org_retention_days UInt16 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS warm_days UInt16 DEFAULT 0;
ALTER TABLE loom.documents
    ADD COLUMN IF NOT EXISTS retention_days UInt16 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS org_retention_days UInt16 DEFAULT 0,
    ADD COLUMN IF NOT EXISTS warm_days UInt16 DEFAULT 0;
ALTER TABLE loom.memory_versions_mv MODIFY QUERY
SELECT
    org,
    namespace,
    agent,
    user_id,
    session_id,
    memory_key,
    memory_type,
    value,
    value_json,
    confidence,
    source_trace,
    version,
    tombstoned_at,
    created_at,
    expires_at,
    pinned,
    run_id,
    entities,
    memory_id,
    redacted_at,
    redaction_reason,
    status,
    requires_review,
    conflict_with,
    duplicate_of,
    evidence_count,
    recall_count,
    last_recalled_at,
    cross_promoted_from_memory_id,
    cross_promoted_from_namespace,
    tags,
    files,
    concepts,
    superseded_by,
    rejection_reason,
    temporal_anchor,
    temporal_confidence,
    updated_at,
    valid_at,
    valid_to,
    invalid_at,
    char_limit,
    reinforcement_count,
    last_reinforced_at,
    mentioned_at,
    source_resource_id,
    content_sha256,
    verified_by,
    verified_at,
    verified_sha256,
    grounding,
    evidence,
    sensitivity,
    actor,
    source_class,
    lock_mode,
    lock_reason,
    lock_until,
    locked_by,
    locked_at,
    on_expire,
    expire_reason,
    retention_days,
    org_retention_days,
    warm_days
FROM loom.memory;

-- When a namespace's own retention or tiering last changed, and when a change last
-- shortened what its rows keep: a lowering is followed by a TTL recalculation per table.
ALTER TABLE loom.namespaces
    ADD COLUMN IF NOT EXISTS retention_changed_at DateTime64(3) DEFAULT 0,
    ADD COLUMN IF NOT EXISTS retention_lowered_at DateTime64(3) DEFAULT 0;

-- An org's default retention for its namespaces that set none. Read by every writer's
-- stamp; nothing writes it in this release.
CREATE TABLE IF NOT EXISTS loom.org_retention
(
    org String,
    retention_days UInt16,
    retention_changed_at DateTime64(3),
    retention_lowered_at DateTime64(3),
    updated_by String,
    updated_at DateTime64(3),
    version UInt64
)
ENGINE = ReplacingMergeTree(version)
ORDER BY org
SETTINGS non_replicated_deduplication_window = 1000;

-- Per (org, namespace, table): the lowering the table's last finished TTL recalculation
-- covered, and the one in flight.
CREATE TABLE IF NOT EXISTS loom.retention_restamps
(
    org String,
    namespace String,
    table_name LowCardinality(String),
    recalc_lowered_at DateTime64(3),
    recalc_issued_lowered_at DateTime64(3),
    recalc_issued_at DateTime64(3),
    updated_at DateTime64(3)
)
ENGINE = ReplacingMergeTree(updated_at)
ORDER BY (org, namespace, table_name)
SETTINGS non_replicated_deduplication_window = 1000;

-- A manual or Loom-issued MATERIALIZE TTL recalculates each part's recorded expiry and
-- leaves the deletion to the next TTL merge, rather than rewriting every part.
ALTER TABLE loom.audit_log MODIFY SETTING materialize_ttl_recalculate_only = 1;
ALTER TABLE loom.agent_events MODIFY SETTING materialize_ttl_recalculate_only = 1;
ALTER TABLE loom.agent_events_private MODIFY SETTING materialize_ttl_recalculate_only = 1;
ALTER TABLE loom.memory MODIFY SETTING materialize_ttl_recalculate_only = 1;
ALTER TABLE loom.memory_versions MODIFY SETTING materialize_ttl_recalculate_only = 1;
ALTER TABLE loom.memory_embeddings MODIFY SETTING materialize_ttl_recalculate_only = 1;
ALTER TABLE loom.conversations MODIFY SETTING materialize_ttl_recalculate_only = 1;
ALTER TABLE loom.chunks MODIFY SETTING materialize_ttl_recalculate_only = 1;
ALTER TABLE loom.documents MODIFY SETTING materialize_ttl_recalculate_only = 1;

-- A later release restamps these tables with a lightweight UPDATE, which needs both.
ALTER TABLE loom.agent_events MODIFY SETTING enable_block_number_column = 1, enable_block_offset_column = 1;
ALTER TABLE loom.agent_events_private MODIFY SETTING enable_block_number_column = 1, enable_block_offset_column = 1;
ALTER TABLE loom.conversations MODIFY SETTING enable_block_number_column = 1, enable_block_offset_column = 1;
ALTER TABLE loom.documents MODIFY SETTING enable_block_number_column = 1, enable_block_offset_column = 1;
ALTER TABLE loom.memory_versions MODIFY SETTING enable_block_number_column = 1, enable_block_offset_column = 1;
