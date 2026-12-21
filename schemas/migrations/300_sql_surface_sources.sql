-- The SQL surface's two sources: `loom.sql_surface_scope`, the caller's granted scope rows,
-- and `loom.sql_surface_restricted`, the namespaces every view leaves out. Here they read
-- ClickHouse, as the views did. Under the Postgres authority every boot and `loom migrate`
-- point them at Postgres through PostgreSQL-engine tables before the grants are copied
-- (server/insights/app/sql_surface_pg.py); no later migration changes them
-- (tests/unit/test_sql_surface_sources.py). The scope source filters on the caller's name
-- in its own SELECT, as a scalar, so that filter reaches the read beneath it.
--
-- Each sql_v1 view is replaced with the same columns and filters, reading each source once
-- per query through a scalar subquery: ClickHouse runs a scalar once and reuses it at every
-- use of the CTE over it.

CREATE VIEW IF NOT EXISTS loom.sql_surface_scope
DEFINER = CURRENT_USER SQL SECURITY DEFINER
AS
SELECT user_name, org, namespace FROM loom.sql_access FINAL
WHERE granted AND user_name = (SELECT currentUser());

CREATE VIEW IF NOT EXISTS loom.sql_surface_restricted
DEFINER = CURRENT_USER SQL SECURITY DEFINER
AS
SELECT org, namespace FROM loom.namespaces FINAL WHERE classification = 'restricted'
UNION ALL
SELECT org, namespace FROM loom.code_repos FINAL WHERE classification = 'restricted';

CREATE OR REPLACE VIEW loom.sql_v1_memories
DEFINER = CURRENT_USER SQL SECURITY DEFINER
AS
WITH
    (SELECT groupUniqArray((org, namespace)) FROM loom.sql_surface_scope) AS scope_rows,
    (SELECT groupUniqArray((org, namespace)) FROM loom.sql_surface_restricted) AS restricted_rows,
scope AS (SELECT r.1 AS org, r.2 AS namespace FROM (SELECT arrayJoin(scope_rows) AS r)),
restricted AS (SELECT r.1 AS org, r.2 AS namespace FROM (SELECT arrayJoin(restricted_rows) AS r))
SELECT
    org, namespace, agent, user_id, session_id, run_id, memory_key, memory_id,
    memory_type,
    if(redacted_at IS NULL AND sensitivity != 'high',
       if(length(toString(value_json)) > 2, toString(value_json), value),
       NULL) AS value,
    multiIf(redacted_at IS NOT NULL, 'redacted', sensitivity = 'high', 'sensitive', '')
        AS value_withheld,
    version, status, confidence, pinned, tags, sensitivity, source_class, actor,
    if(redacted_at IS NULL AND sensitivity != 'high', content_sha256, NULL) AS content_sha256,
    created_at, updated_at, expires_at, valid_at, invalid_at
FROM loom.memory FINAL
WHERE tombstoned_at IS NULL
  AND status NOT IN ('rejected', 'tombstoned')
  AND ((org, namespace) IN (SELECT org, namespace FROM scope)
       OR org IN (SELECT org FROM scope WHERE namespace = '*')
       OR (SELECT count() FROM scope WHERE org = '*') > 0)
  AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
  AND NOT match(namespace, '^(acl|crs)-[0-9a-f]{24}$');

CREATE OR REPLACE VIEW loom.sql_v1_memory_history
DEFINER = CURRENT_USER SQL SECURITY DEFINER
AS
WITH
    (SELECT groupUniqArray((org, namespace)) FROM loom.sql_surface_scope) AS scope_rows,
    (SELECT groupUniqArray((org, namespace)) FROM loom.sql_surface_restricted) AS restricted_rows,
scope AS (SELECT r.1 AS org, r.2 AS namespace FROM (SELECT arrayJoin(scope_rows) AS r)),
restricted AS (SELECT r.1 AS org, r.2 AS namespace FROM (SELECT arrayJoin(restricted_rows) AS r))
SELECT
    org, namespace, agent, user_id, session_id, run_id, memory_key, memory_id,
    memory_type,
    if(redacted_at IS NULL AND NOT ever_high,
       if(length(toString(value_json)) > 2, toString(value_json), value),
       NULL) AS value,
    multiIf(redacted_at IS NOT NULL, 'redacted', ever_high, 'sensitive', '') AS value_withheld,
    version, status, confidence, pinned, tags, sensitivity, source_class, actor,
    if(redacted_at IS NULL AND NOT ever_high, content_sha256, NULL) AS content_sha256,
    created_at, updated_at, tombstoned_at
FROM
(
    SELECT *,
        max(sensitivity = 'high') OVER (
            PARTITION BY org, namespace, agent, user_id, session_id, memory_key) AS ever_high
    FROM loom.memory_versions FINAL
    WHERE ((org, namespace) IN (SELECT org, namespace FROM scope)
           OR org IN (SELECT org FROM scope WHERE namespace = '*')
           OR (SELECT count() FROM scope WHERE org = '*') > 0)
      AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
      AND NOT match(namespace, '^(acl|crs)-[0-9a-f]{24}$')
)
WHERE status != 'rejected';

CREATE OR REPLACE VIEW loom.sql_v1_conversations
DEFINER = CURRENT_USER SQL SECURITY DEFINER
AS
WITH
    (SELECT groupUniqArray((org, namespace)) FROM loom.sql_surface_scope) AS scope_rows,
    (SELECT groupUniqArray((org, namespace)) FROM loom.sql_surface_restricted) AS restricted_rows,
scope AS (SELECT r.1 AS org, r.2 AS namespace FROM (SELECT arrayJoin(scope_rows) AS r)),
restricted AS (SELECT r.1 AS org, r.2 AS namespace FROM (SELECT arrayJoin(restricted_rows) AS r))
SELECT
    org, namespace, agent, user_id, thread_id, msg_id,
    argMax(role, c.ts) AS role,
    argMax(content, c.ts) AS content,
    max(tokens) AS tokens,
    argMax(run_id, c.ts) AS run_id,
    max(c.ts) AS ts
FROM loom.conversations AS c
WHERE ((org, namespace) IN (SELECT org, namespace FROM scope)
       OR org IN (SELECT org FROM scope WHERE namespace = '*')
       OR (SELECT count() FROM scope WHERE org = '*') > 0)
  AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
  AND NOT match(namespace, '^(acl|crs)-[0-9a-f]{24}$')
GROUP BY org, namespace, agent, user_id, thread_id, msg_id
HAVING countIf(c.tombstoned_at IS NOT NULL) = 0;

-- Scope and window pins sit in each physical branch, before UNION and masking,
-- so partition and primary-key pruning do not depend on subquery pushdown.
CREATE OR REPLACE VIEW loom.sql_v1_agent_events
DEFINER = CURRENT_USER SQL SECURITY DEFINER
AS
WITH
    (SELECT groupUniqArray((org, namespace)) FROM loom.sql_surface_scope) AS scope_rows,
    (SELECT groupUniqArray((org, namespace)) FROM loom.sql_surface_restricted) AS restricted_rows,
scope AS (SELECT r.1 AS org, r.2 AS namespace FROM (SELECT arrayJoin(scope_rows) AS r)),
restricted AS (SELECT r.1 AS org, r.2 AS namespace FROM (SELECT arrayJoin(restricted_rows) AS r))
SELECT
    ts, org, namespace, agent, user_id, session_id, run_id, operation, kind, request_id,
    trace_id, latency_ms, success, error_code, status_class, memory_key, input_tokens,
    output_tokens, embedding_tokens, llm_calls, upstream_cost_usd, bytes_written, model,
    consumer, subject, transport
FROM (SELECT raw.ts AS ts, raw.org AS org, raw.namespace AS namespace, raw.agent AS agent, raw.user_id AS user_id, raw.session_id AS session_id, raw.run_id AS run_id, raw.operation AS operation, raw.request_id AS request_id, raw.trace_id AS trace_id, raw.memory_key AS memory_key, raw.impersonated_by AS impersonated_by, raw.kind AS kind, raw.build_commit AS build_commit, raw.instance AS instance, raw.instance_label AS instance_label, raw.consumer AS consumer, raw.traffic_class AS traffic_class, raw.subject AS subject, raw.transport AS transport, raw.slo_class AS slo_class, raw.budget_ms AS budget_ms, raw.ingested_at AS ingested_at, raw.mirror_marked AS mirror_marked, CAST(if(raw.mirror_marked != 0, CAST(0, 'UInt32'), raw.latency_ms), 'UInt32') AS latency_ms, CAST(if(raw.mirror_marked != 0, CAST(0, 'UInt32'), raw.input_tokens), 'UInt32') AS input_tokens, CAST(if(raw.mirror_marked != 0, CAST(0, 'UInt32'), raw.output_tokens), 'UInt32') AS output_tokens, CAST(if(raw.mirror_marked != 0, CAST(0, 'UInt32'), raw.embedding_tokens), 'UInt32') AS embedding_tokens, CAST(if(raw.mirror_marked != 0, CAST(0, 'Decimal(18, 6)'), raw.upstream_cost_usd), 'Decimal(18, 6)') AS upstream_cost_usd, CAST(if(raw.mirror_marked != 0, CAST(0, 'UInt64'), raw.bytes_written), 'UInt64') AS bytes_written, CAST(if(raw.mirror_marked != 0, CAST(false, 'Bool'), raw.success), 'Bool') AS success, CAST(if(raw.mirror_marked != 0, CAST('', 'LowCardinality(String)'), raw.error_code), 'LowCardinality(String)') AS error_code, CAST(if(raw.mirror_marked != 0, CAST(map(), 'Map(LowCardinality(String), String)'), raw.args), 'Map(LowCardinality(String), String)') AS args, CAST(if(raw.mirror_marked != 0, CAST('', 'LowCardinality(String)'), raw.model), 'LowCardinality(String)') AS model, CAST(if(raw.mirror_marked != 0, CAST(0, 'UInt16'), raw.llm_calls), 'UInt16') AS llm_calls, CAST(if(raw.mirror_marked != 0, CAST(0, 'UInt32'), raw.response_tokens), 'UInt32') AS response_tokens, CAST(if(raw.mirror_marked != 0, CAST('', 'LowCardinality(String)'), raw.status_class), 'LowCardinality(String)') AS status_class FROM (SELECT ts, org, namespace, agent, user_id, session_id, run_id, operation, request_id, trace_id, latency_ms, input_tokens, output_tokens, embedding_tokens, upstream_cost_usd, bytes_written, success, error_code, memory_key, impersonated_by, kind, args, model, llm_calls, build_commit, instance, instance_label, consumer, response_tokens, traffic_class, subject, transport, slo_class, status_class, budget_ms, ingested_at, mirror_marked FROM loom.agent_events WHERE ((org, namespace) IN (SELECT org, namespace FROM scope)
       OR org IN (SELECT org FROM scope WHERE namespace = '*')
       OR (SELECT count() FROM scope WHERE org = '*') > 0)
  AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
  AND NOT match(namespace, '^(acl|crs)-[0-9a-f]{24}$')
  AND ts >= toStartOfDay(now(), 'UTC') - INTERVAL 31 DAY UNION ALL SELECT ts, org, namespace, agent, user_id, session_id, run_id, operation, request_id, trace_id, latency_ms, input_tokens, output_tokens, embedding_tokens, upstream_cost_usd, bytes_written, success, error_code, memory_key, impersonated_by, kind, args, model, llm_calls, build_commit, instance, instance_label, consumer, response_tokens, traffic_class, subject, transport, slo_class, status_class, budget_ms, ingested_at, mirror_marked FROM loom.agent_events_private WHERE ((org, namespace) IN (SELECT org, namespace FROM scope)
       OR org IN (SELECT org FROM scope WHERE namespace = '*')
       OR (SELECT count() FROM scope WHERE org = '*') > 0)
  AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
  AND NOT match(namespace, '^(acl|crs)-[0-9a-f]{24}$')
  AND ts >= toStartOfDay(now(), 'UTC') - INTERVAL 31 DAY) AS raw
      WHERE NOT match(raw.namespace, '^(acl|crs)-[0-9a-f]{24}$'))
WHERE ((org, namespace) IN (SELECT org, namespace FROM scope)
       OR org IN (SELECT org FROM scope WHERE namespace = '*')
       OR (SELECT count() FROM scope WHERE org = '*') > 0)
  AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
  AND NOT match(namespace, '^(acl|crs)-[0-9a-f]{24}$')
  AND ts >= toStartOfDay(now(), 'UTC') - INTERVAL 31 DAY;

CREATE OR REPLACE VIEW loom.sql_v1_usage_daily
DEFINER = CURRENT_USER SQL SECURITY DEFINER
AS
WITH
    (SELECT groupUniqArray((org, namespace)) FROM loom.sql_surface_scope) AS scope_rows,
    (SELECT groupUniqArray((org, namespace)) FROM loom.sql_surface_restricted) AS restricted_rows,
scope AS (SELECT r.1 AS org, r.2 AS namespace FROM (SELECT arrayJoin(scope_rows) AS r)),
restricted AS (SELECT r.1 AS org, r.2 AS namespace FROM (SELECT arrayJoin(restricted_rows) AS r))
SELECT
    toDate(ts, 'UTC') AS day, org, namespace, agent, operation, kind,
    count() AS ops,
    countIf(mirror_marked = 0 AND NOT success) AS errors,
    sum(input_tokens) AS input_tokens,
    sum(output_tokens) AS output_tokens,
    sum(embedding_tokens) AS embedding_tokens,
    sumIf(llm_calls, mirror_marked = 0) AS llm_calls,
    sum(upstream_cost_usd) AS upstream_cost_usd,
    sumIf(bytes_written, mirror_marked = 0) AS bytes_written,
    sumIf(latency_ms, mirror_marked = 0) AS latency_sum_ms,
    ifNotFinite((quantilesIf(0.5, 0.95)(latency_ms, mirror_marked = 0) AS q)[1], 0) AS latency_p50_ms,
    ifNotFinite(q[2], 0) AS latency_p95_ms
FROM (
    SELECT raw.ts AS ts, raw.org AS org, raw.namespace AS namespace,
        if(raw.mirror_marked = 0, raw.agent, '-') AS agent,
        if(raw.mirror_marked = 0, raw.operation, '-') AS operation,
        if(raw.mirror_marked = 0, raw.kind, '-') AS kind,
        raw.mirror_marked AS mirror_marked, raw.success AS success,
        raw.input_tokens AS input_tokens, raw.output_tokens AS output_tokens,
        raw.embedding_tokens AS embedding_tokens, raw.llm_calls AS llm_calls,
        raw.upstream_cost_usd AS upstream_cost_usd, raw.bytes_written AS bytes_written,
        raw.latency_ms AS latency_ms
    FROM (SELECT ts, org, namespace, agent, user_id, session_id, run_id, operation, request_id, trace_id, latency_ms, input_tokens, output_tokens, embedding_tokens, upstream_cost_usd, bytes_written, success, error_code, memory_key, impersonated_by, kind, args, model, llm_calls, build_commit, instance, instance_label, consumer, response_tokens, traffic_class, subject, transport, slo_class, status_class, budget_ms, ingested_at, mirror_marked FROM loom.agent_events WHERE ((org, namespace) IN (SELECT org, namespace FROM scope)
       OR org IN (SELECT org FROM scope WHERE namespace = '*')
       OR (SELECT count() FROM scope WHERE org = '*') > 0)
  AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
  AND NOT match(namespace, '^(acl|crs)-[0-9a-f]{24}$')
  AND ts >= toStartOfDay(now(), 'UTC') - INTERVAL 31 DAY UNION ALL SELECT ts, org, namespace, agent, user_id, session_id, run_id, operation, request_id, trace_id, latency_ms, input_tokens, output_tokens, embedding_tokens, upstream_cost_usd, bytes_written, success, error_code, memory_key, impersonated_by, kind, args, model, llm_calls, build_commit, instance, instance_label, consumer, response_tokens, traffic_class, subject, transport, slo_class, status_class, budget_ms, ingested_at, mirror_marked FROM loom.agent_events_private WHERE ((org, namespace) IN (SELECT org, namespace FROM scope)
       OR org IN (SELECT org FROM scope WHERE namespace = '*')
       OR (SELECT count() FROM scope WHERE org = '*') > 0)
  AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
  AND NOT match(namespace, '^(acl|crs)-[0-9a-f]{24}$')
  AND ts >= toStartOfDay(now(), 'UTC') - INTERVAL 31 DAY) AS raw
    WHERE ((org, namespace) IN (SELECT org, namespace FROM scope)
       OR org IN (SELECT org FROM scope WHERE namespace = '*')
       OR (SELECT count() FROM scope WHERE org = '*') > 0)
  AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
  AND NOT match(namespace, '^(acl|crs)-[0-9a-f]{24}$')
  AND ts >= toStartOfDay(now(), 'UTC') - INTERVAL 31 DAY
)
GROUP BY day, org, namespace, agent, operation, kind;

CREATE OR REPLACE VIEW loom.sql_v1_runs
DEFINER = CURRENT_USER SQL SECURITY DEFINER
AS
WITH
    (SELECT groupUniqArray((org, namespace)) FROM loom.sql_surface_scope) AS scope_rows,
    (SELECT groupUniqArray((org, namespace)) FROM loom.sql_surface_restricted) AS restricted_rows,
scope AS (SELECT r.1 AS org, r.2 AS namespace FROM (SELECT arrayJoin(scope_rows) AS r)),
restricted AS (SELECT r.1 AS org, r.2 AS namespace FROM (SELECT arrayJoin(restricted_rows) AS r))
SELECT org, namespace, run_id, agent, user_id, session_id, status,
       started_at, completed_at, grade, graded_at,
       length(memories_used) AS memories_reported
FROM loom.agent_runs FINAL
WHERE ((org, namespace) IN (SELECT org, namespace FROM scope)
       OR org IN (SELECT org FROM scope WHERE namespace = '*')
       OR (SELECT count() FROM scope WHERE org = '*') > 0)
  AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
  AND NOT match(namespace, '^(acl|crs)-[0-9a-f]{24}$');
