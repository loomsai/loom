-- A signed integration credential is the only source of captured-memory provenance.
-- `capture_sha256` is the content hash the origin was stamped for: an older build's
-- revision carries both columns forward, and a changed value no longer matches.
ALTER TABLE loom.memory
    ADD COLUMN IF NOT EXISTS capture_origin LowCardinality(String) DEFAULT '';
ALTER TABLE loom.memory
    ADD COLUMN IF NOT EXISTS capture_sha256 String DEFAULT '';
ALTER TABLE loom.memory_versions
    ADD COLUMN IF NOT EXISTS capture_origin LowCardinality(String) DEFAULT '';
ALTER TABLE loom.memory_versions
    ADD COLUMN IF NOT EXISTS capture_sha256 String DEFAULT '';
ALTER TABLE loom.namespaces
    ADD COLUMN IF NOT EXISTS captured_conflict_policy LowCardinality(String) DEFAULT 'manual_review';
ALTER TABLE loom.namespaces
    ADD COLUMN IF NOT EXISTS captured_conflict_confidence Float64 DEFAULT 0.98;
-- Modify the insert trigger in place while adding provenance to its query.
ALTER TABLE loom.memory_versions_mv MODIFY QUERY
SELECT
    org, namespace, agent, user_id, session_id, memory_key, memory_type, value,
    value_json, confidence, source_trace, version, tombstoned_at, created_at,
    expires_at, pinned, run_id, entities, memory_id, redacted_at, redaction_reason,
    status, requires_review, conflict_with, duplicate_of, evidence_count, recall_count, last_recalled_at,
    cross_promoted_from_memory_id, cross_promoted_from_namespace, tags, files, concepts,
    superseded_by, rejection_reason, temporal_anchor, temporal_confidence, updated_at,
    valid_at, valid_to, invalid_at, char_limit, reinforcement_count, last_reinforced_at,
    mentioned_at, source_resource_id, content_sha256, verified_by, verified_at,
    verified_sha256, grounding, evidence, sensitivity, actor, source_class, lock_mode,
    lock_reason, lock_until, locked_by, locked_at, on_expire, expire_reason,
    retention_days, org_retention_days, warm_days, capture_origin, capture_sha256
FROM loom.memory;
