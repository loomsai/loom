-- Run on the analytics ClickHouse service.
CREATE DATABASE IF NOT EXISTS loom_product_analytics;

CREATE TABLE IF NOT EXISTS loom_product_analytics.adoption_reports
(
    installation_id String,
    window_start DateTime('UTC'),
    window_end DateTime('UTC'),
    day Date,
    schema_version UInt8,
    loom_version LowCardinality(String),
    clickhouse_version LowCardinality(String),
    clickhouse_hosting LowCardinality(String),
    postgres_hosting LowCardinality(String),
    postgres_version LowCardinality(String),
    auth_required Nullable(Bool),
    total_namespaces UInt64,
    requests UInt64,
    successful_requests UInt64,
    server_errors UInt64,
    active_orgs UInt64,
    active_namespaces UInt64,
    active_agents UInt64,
    active_sessions UInt64,
    memory_requests UInt64,
    code_requests UInt64,
    knowledge_requests UInt64,
    conversation_requests UInt64,
    tracker_requests UInt64,
    task_requests UInt64,
    mcp_requests UInt64,
    http_requests UInt64,
    llm_calls UInt64,
    input_tokens UInt64,
    output_tokens UInt64,
    embedding_tokens UInt64,
    user_domains Array(Tuple(domain String, user_count UInt64, successful_requests UInt64)),
    active_accounts Nullable(UInt64),
    active_accounts_30d Nullable(UInt64),
    active_accounts_90d Nullable(UInt64),
    active_accounts_365d Nullable(UInt64),
    registered_users Nullable(UInt64),
    serving_processes Nullable(UInt64),
    daily_successful_requests Nullable(UInt64),
    domain_activity Array(Tuple(domain String, active_accounts UInt64, successful_requests UInt64, serving_processes Nullable(UInt64))),
    received_at DateTime64(3, 'UTC') DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(received_at)
PARTITION BY toYYYYMM(day)
ORDER BY (installation_id, window_start)
TTL received_at + INTERVAL 400 DAY
SETTINGS non_replicated_deduplication_window = 10000;

ALTER TABLE loom_product_analytics.adoption_reports
    ADD COLUMN IF NOT EXISTS clickhouse_hosting LowCardinality(String),
    ADD COLUMN IF NOT EXISTS postgres_hosting LowCardinality(String),
    ADD COLUMN IF NOT EXISTS postgres_version LowCardinality(String),
    ADD COLUMN IF NOT EXISTS auth_required Nullable(Bool),
    ADD COLUMN IF NOT EXISTS active_accounts Nullable(UInt64),
    ADD COLUMN IF NOT EXISTS active_accounts_30d Nullable(UInt64),
    ADD COLUMN IF NOT EXISTS active_accounts_90d Nullable(UInt64),
    ADD COLUMN IF NOT EXISTS active_accounts_365d Nullable(UInt64),
    ADD COLUMN IF NOT EXISTS registered_users Nullable(UInt64),
    ADD COLUMN IF NOT EXISTS serving_processes Nullable(UInt64),
    ADD COLUMN IF NOT EXISTS daily_successful_requests Nullable(UInt64),
    ADD COLUMN IF NOT EXISTS domain_activity Array(Tuple(domain String, active_accounts UInt64, successful_requests UInt64, serving_processes Nullable(UInt64)));

-- Deduplicate windows even when a retry lands after the insert deduplication window.
CREATE OR REPLACE VIEW loom_product_analytics.loom_adoption_windows AS
SELECT * EXCEPT (received_at) FROM loom_product_analytics.adoption_reports FINAL;

CREATE TABLE IF NOT EXISTS loom_product_analytics.adoption_domain_snapshots
(
    schema_version UInt8,
    installation_id String,
    day Date,
    observed_at DateTime('UTC'),
    loom_version LowCardinality(String),
    clickhouse_version LowCardinality(String),
    clickhouse_hosting LowCardinality(String),
    postgres_hosting LowCardinality(String),
    postgres_version LowCardinality(String),
    auth_required Nullable(Bool),
    successful_requests Nullable(UInt64),
    active_accounts Nullable(UInt64),
    domain_activity Array(Tuple(domain String, active_accounts UInt64, successful_requests UInt64, serving_processes Nullable(UInt64)))
)
ENGINE = ReplacingMergeTree(observed_at)
ORDER BY (day, installation_id)
TTL observed_at + INTERVAL 2 DAY
SETTINGS non_replicated_deduplication_window = 10000;

ALTER TABLE loom_product_analytics.adoption_domain_snapshots
    ADD COLUMN IF NOT EXISTS clickhouse_hosting LowCardinality(String),
    ADD COLUMN IF NOT EXISTS postgres_hosting LowCardinality(String),
    ADD COLUMN IF NOT EXISTS postgres_version LowCardinality(String),
    ADD COLUMN IF NOT EXISTS auth_required Nullable(Bool),
    ADD COLUMN IF NOT EXISTS successful_requests Nullable(UInt64),
    ADD COLUMN IF NOT EXISTS active_accounts Nullable(UInt64);

-- Snapshots count from midnight. Replacing a snapshot must not erase an earlier scope for that day.
CREATE TABLE IF NOT EXISTS loom_product_analytics.adoption_unassigned_snapshot_days
(
    installation_id String,
    day Date
)
ENGINE = ReplacingMergeTree
PARTITION BY toYYYYMM(day)
ORDER BY (installation_id, day)
TTL day + INTERVAL 410 DAY;

-- Recreated on every apply so a changed rule replaces the running view; the backfill below
-- records any snapshot that arrives in between.
DROP VIEW IF EXISTS loom_product_analytics.loom_adoption_record_unassigned_snapshot_day;

CREATE MATERIALIZED VIEW IF NOT EXISTS loom_product_analytics.loom_adoption_record_unassigned_snapshot_day
TO loom_product_analytics.adoption_unassigned_snapshot_days
SQL SECURITY DEFINER AS
SELECT installation_id, day
FROM loom_product_analytics.adoption_domain_snapshots
WHERE if(isNull(auth_required), false, NOT auth_required OR successful_requests IS NULL)
    AND loom_version != '0.0.0-smoke' AND clickhouse_version != '0.0.0-smoke';

INSERT INTO loom_product_analytics.adoption_unassigned_snapshot_days (installation_id, day)
SELECT DISTINCT installation_id, day
FROM loom_product_analytics.adoption_domain_snapshots
WHERE if(isNull(auth_required), false, NOT auth_required OR successful_requests IS NULL)
    AND loom_version != '0.0.0-smoke' AND clickhouse_version != '0.0.0-smoke';

CREATE TABLE IF NOT EXISTS loom_product_analytics.adoption_enrollments
(
    installation_id String,
    company_id String,
    company_name String,
    is_internal UInt8,
    managed_stage UInt8,
    recorded_at DateTime64(3, 'UTC') DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(recorded_at)
ORDER BY installation_id;

CREATE VIEW IF NOT EXISTS loom_product_analytics.loom_adoption_enrollments AS
SELECT * EXCEPT (recorded_at) FROM loom_product_analytics.adoption_enrollments FINAL;

CREATE TABLE IF NOT EXISTS loom_product_analytics.oss_metrics
(
    day Date,
    source LowCardinality(String),
    artifact String,
    metric LowCardinality(String),
    value UInt64,
    recorded_at DateTime64(3, 'UTC') DEFAULT now64(3)
)
ENGINE = ReplacingMergeTree(recorded_at)
ORDER BY (day, source, artifact, metric);

CREATE VIEW IF NOT EXISTS loom_product_analytics.loom_oss_metrics_daily AS
SELECT * EXCEPT (recorded_at) FROM loom_product_analytics.oss_metrics FINAL;

CREATE OR REPLACE VIEW loom_product_analytics.loom_completed_adoption_windows AS
SELECT *
FROM loom_product_analytics.loom_adoption_windows
WHERE window_end <= now('UTC')
    AND loom_version != '0.0.0-smoke'
    AND clickhouse_version != '0.0.0-smoke';

CREATE OR REPLACE VIEW loom_product_analytics.loom_external_adoption_windows AS
SELECT *
FROM loom_product_analytics.loom_completed_adoption_windows
WHERE installation_id NOT IN (
    SELECT installation_id FROM loom_product_analytics.loom_adoption_enrollments WHERE is_internal = 1
);

-- Roll up the two reporting windows per day. Distinct identifier counts cannot be added.
CREATE OR REPLACE VIEW loom_product_analytics.loom_adoption_daily AS
WITH
    schema_version = 3 AND window_end = toDateTime(day + 1, 'UTC') AS complete_day,
    sum(report.successful_requests) AS window_successes,
    greatest(window_successes, ifNull(maxOrNullIf(daily_successful_requests, complete_day), 0)) AS daily_successes
SELECT
    installation_id,
    day,
    argMax(loom_version, window_start) AS loom_version,
    argMax(clickhouse_version, window_start) AS clickhouse_version,
    argMax(clickhouse_hosting, window_start) AS clickhouse_hosting,
    argMax(postgres_hosting, window_start) AS postgres_hosting,
    argMax(postgres_version, window_start) AS postgres_version,
    argMaxOrNull(auth_required, window_start) AS auth_required,
    countIf((ifNull(NOT report.auth_required, false) OR schema_version = 1)
        AND (report.successful_requests > 0 OR ifNull(daily_successful_requests, 0) > 0)) = 0 AS installation_scope,
    max(window_end) AS reported_at,
    sum(report.requests) + toUInt64(daily_successes - window_successes) AS requests,
    daily_successes AS successful_requests,
    sum(server_errors) AS server_errors,
    max(total_namespaces) AS total_namespaces,
    max(active_orgs) AS active_orgs,
    max(active_namespaces) AS active_namespaces,
    max(active_agents) AS active_agents,
    max(active_sessions) AS active_sessions,
    sum(memory_requests) AS memory_requests,
    sum(code_requests) AS code_requests,
    sum(knowledge_requests) AS knowledge_requests,
    sum(conversation_requests) AS conversation_requests,
    sum(tracker_requests) AS tracker_requests,
    sum(task_requests) AS task_requests,
    sum(mcp_requests) AS mcp_requests,
    sum(http_requests) AS http_requests,
    sum(llm_calls) AS llm_calls,
    sum(input_tokens) AS input_tokens,
    sum(output_tokens) AS output_tokens,
    sum(embedding_tokens) AS embedding_tokens,
    groupBitOr(toUInt8(if(window_start = toDateTime(day, 'UTC'), 1, 2))) AS report_windows,
    report_windows = 3 OR isNotNull(maxOrNullIf(daily_successful_requests, complete_day)) AS day_complete,
    maxOrNullIf(active_accounts, complete_day) AS active_accounts,
    maxOrNullIf(registered_users, complete_day) AS registered_users,
    -- The distinct contact addresses at domains with successful requests that day: each
    -- address has one domain, so the domain counts add up. A report without domains names
    -- no contacts, which is not a count of zero.
    maxOrNullIf(if(empty(user_domains), NULL, arraySum(item -> item.user_count, user_domains)),
                complete_day) AS contact_users,
    maxOrNullIf(serving_processes, complete_day) AS serving_processes
FROM loom_product_analytics.loom_completed_adoption_windows AS report
GROUP BY installation_id, day;

CREATE OR REPLACE VIEW loom_product_analytics.loom_external_adoption_daily AS
SELECT *
FROM loom_product_analytics.loom_adoption_daily
WHERE installation_id NOT IN (
    SELECT installation_id FROM loom_product_analytics.loom_adoption_enrollments WHERE is_internal = 1
);

-- Complete-day reports can cover the same requests as earlier half-day reports.
CREATE OR REPLACE VIEW loom_product_analytics.loom_adoption_domain_daily AS
WITH
    schema_version = 3 AND window_end = toDateTime(day + 1, 'UTC') AND daily_successful_requests IS NOT NULL AS complete_day,
    schema_version = 2 OR complete_day AS disclosed,
    disclosed AND counts.successful_requests > 0 AS has_activity
SELECT
    installation_id,
    day,
    counts.domain AS domain,
    greatest(
        sumIf(counts.successful_requests, schema_version IN (1, 2)),
        maxIf(counts.successful_requests, complete_day)
    ) AS requests,
    argMax(counts.user_count, window_start) AS accounts,
    greatest(
        sumIf(counts.successful_requests, schema_version = 2),
        maxIf(counts.successful_requests, complete_day)
    ) AS disclosed_requests,
    groupBitOrIf(
        toUInt8(multiIf(complete_day, 3, window_start = toDateTime(day, 'UTC'), 1, 2)),
        disclosed
    ) AS disclosed_windows,
    countIf(disclosed) > 0 AS disclosure_reports,
    maxIf(window_end, has_activity) AS reported_at,
    argMaxIf(report.loom_version, window_end, has_activity) AS loom_version,
    argMaxIf(report.clickhouse_hosting, window_end, has_activity) AS clickhouse_hosting,
    argMaxIf(report.clickhouse_version, window_end, has_activity) AS clickhouse_version,
    argMaxIf(report.postgres_hosting, window_end, has_activity) AS postgres_hosting,
    argMaxIf(report.postgres_version, window_end, has_activity) AS postgres_version
FROM loom_product_analytics.loom_external_adoption_windows AS report
LEFT ARRAY JOIN user_domains AS counts
GROUP BY installation_id, day, domain;

-- Attributed request and account counts stay in the restricted domain view.
CREATE VIEW IF NOT EXISTS loom_product_analytics.loom_adoption_top_domains_30d
SQL SECURITY DEFINER AS
SELECT domain, sum(instance_requests) AS successful_requests, countIf(instance_requests > 0) AS installations,
       sum(latest_accounts) AS accounts
FROM (
    SELECT domain, installation_id, sum(requests) AS instance_requests,
           argMax(accounts, day) AS latest_accounts
    FROM loom_product_analytics.loom_adoption_domain_daily
    WHERE day >= toDate(now('UTC')) - 30 AND day < toDate(now('UTC'))
    GROUP BY domain, installation_id
)
GROUP BY domain
HAVING successful_requests > 0
ORDER BY successful_requests DESC, domain
LIMIT 50;

-- Keep partial counts only while the domain is disclosed and final counts are unavailable.
CREATE OR REPLACE VIEW loom_product_analytics.loom_adoption_live_domains AS
SELECT snapshot.day, snapshot.installation_id,
       if(completed.present = 0, snapshot.loom_version, completed.loom_version) AS loom_version,
       if(completed.present = 0, snapshot.clickhouse_version, completed.clickhouse_version) AS clickhouse_version,
       if(completed.present = 0, snapshot.clickhouse_hosting, completed.clickhouse_hosting) AS clickhouse_hosting,
       if(completed.present = 0, snapshot.postgres_hosting, completed.postgres_hosting) AS postgres_hosting,
       if(completed.present = 0, snapshot.postgres_version, completed.postgres_version) AS postgres_version,
       if(completed.present = 0, snapshot.observed_at, completed.window_end) AS reported_at,
       arrayMap(item -> CAST((
           item.domain, item.active_accounts,
           if(completed.present = 0, item.successful_requests, completed.requests[item.domain]),
           item.serving_processes
       ), 'Tuple(domain String, active_accounts UInt64, successful_requests UInt64, serving_processes Nullable(UInt64))'),
       arrayFilter(item -> completed.present = 0 OR (
           mapContains(completed.requests, item.domain) AND NOT has(completed.measured, item.domain)
       ), snapshot.domain_activity)) AS domain_activity
FROM (
    SELECT day, installation_id, loom_version, clickhouse_version, clickhouse_hosting,
           postgres_hosting, postgres_version, observed_at, domain_activity
    FROM loom_product_analytics.adoption_domain_snapshots FINAL
    WHERE day BETWEEN toDate(now('UTC')) - 1 AND toDate(now('UTC'))
        AND observed_at BETWEEN now('UTC') - INTERVAL 2 HOUR AND now('UTC')
        AND loom_version != '0.0.0-smoke'
        AND clickhouse_version != '0.0.0-smoke'
        AND installation_id NOT IN (
            SELECT installation_id FROM loom_product_analytics.loom_adoption_enrollments WHERE is_internal = 1
        )
) AS snapshot
LEFT JOIN (
    SELECT day, installation_id, loom_version, clickhouse_version, clickhouse_hosting,
           postgres_hosting, postgres_version, window_end, 1 AS present,
           mapFromArrays(arrayMap(item -> item.domain, user_domains),
                         arrayMap(item -> item.successful_requests, user_domains)) AS requests,
           arrayMap(item -> item.domain, domain_activity) AS measured
    FROM loom_product_analytics.loom_external_adoption_windows
    WHERE schema_version = 3 AND window_end = toDateTime(day + 1, 'UTC')
        AND day >= toDate(now('UTC')) - 1
) AS completed USING (day, installation_id)
SETTINGS join_use_nulls = 0;

-- Only reports covered by the public domain-sharing notice supply names.
CREATE OR REPLACE VIEW loom_product_analytics.loom_adoption_disclosed_domain_daily AS
WITH
    toDate(now('UTC')) AS today_utc,
    tuple(report.reported_at, report.completed) AS version_order
SELECT day, installation_id, domain, max(attributed_requests) AS disclosed_requests,
       max(report.reported_at) AS reported_at,
       argMax(report.loom_version, version_order) AS loom_version,
       argMax(report.clickhouse_hosting, version_order) AS clickhouse_hosting,
       argMax(report.clickhouse_version, version_order) AS clickhouse_version,
       argMax(report.postgres_hosting, version_order) AS postgres_hosting,
       argMax(report.postgres_version, version_order) AS postgres_version
FROM (
    SELECT day, installation_id, domain, disclosed_requests AS attributed_requests, 1 AS completed,
           reported_at, loom_version, clickhouse_hosting, clickhouse_version, postgres_hosting, postgres_version
    FROM loom_product_analytics.loom_adoption_domain_daily
    WHERE day <= today_utc AND disclosed_requests > 0
    UNION ALL
    SELECT day, installation_id, counts.domain, counts.successful_requests, 0,
           reported_at, loom_version, clickhouse_hosting, clickhouse_version, postgres_hosting, postgres_version
    FROM loom_product_analytics.loom_adoption_live_domains
    ARRAY JOIN domain_activity AS counts
    WHERE counts.successful_requests > 0
) AS report
GROUP BY day, installation_id, domain;

CREATE OR REPLACE VIEW loom_product_analytics.loom_adoption_disclosed_domains AS
WITH toDate(now('UTC')) AS today_utc
SELECT
    domain,
    sumIf(disclosed_requests, day >= today_utc - 30) AS successful_requests_30d,
    sum(disclosed_requests) AS successful_requests_90d
FROM loom_product_analytics.loom_adoption_disclosed_domain_daily
WHERE day >= today_utc - 90
GROUP BY domain;

-- Complete reports replace snapshots. Before day close, keep the largest observed request total.
CREATE OR REPLACE VIEW loom_product_analytics.loom_adoption_installation_activity AS
SELECT
    installation_id, day,
    argMax(activity.successful_requests, ordering) AS successful_requests,
    argMaxOrNull(activity.active_accounts, ordering) AS active_accounts,
    argMaxOrNull(activity.auth_required, activity.reported_at) AS auth_required,
    minIf(activity.installation_scope, activity.successful_requests > 0)
        AND (installation_id, day) NOT IN (
            SELECT installation_id, day FROM loom_product_analytics.adoption_unassigned_snapshot_days
        ) AS installation_scope,
    argMax(loom_version, ordering) AS loom_version,
    argMax(clickhouse_version, ordering) AS clickhouse_version,
    argMax(clickhouse_hosting, ordering) AS clickhouse_hosting,
    argMax(postgres_version, ordering) AS postgres_version,
    argMax(postgres_hosting, ordering) AS postgres_hosting,
    max(activity.day_complete) AS day_complete,
    max(activity.reported_at) AS reported_at
FROM (
    SELECT *, tuple(day_complete, successful_requests, reported_at) AS ordering
    FROM (
        SELECT installation_id, day, successful_requests, active_accounts, auth_required,
               loom_version, clickhouse_version, clickhouse_hosting, postgres_version, postgres_hosting,
               reported_at, day_complete, installation_scope
        FROM loom_product_analytics.loom_external_adoption_daily
        UNION ALL
        SELECT installation_id, day,
               ifNull(snapshot.successful_requests, arraySum(item -> item.successful_requests, domain_activity)),
               active_accounts, auth_required, loom_version, clickhouse_version, clickhouse_hosting,
               postgres_version, postgres_hosting, observed_at, false,
               if(isNull(auth_required), true, auth_required AND isNotNull(snapshot.successful_requests))
        FROM loom_product_analytics.adoption_domain_snapshots AS snapshot FINAL
        WHERE day BETWEEN toDate(now('UTC')) - 1 AND toDate(now('UTC'))
            AND observed_at BETWEEN now('UTC') - INTERVAL 2 HOUR AND now('UTC')
            AND loom_version != '0.0.0-smoke'
            AND clickhouse_version != '0.0.0-smoke'
            AND installation_id NOT IN (
                SELECT installation_id FROM loom_product_analytics.loom_adoption_enrollments WHERE is_internal = 1
            )
    )
) AS activity
GROUP BY installation_id, day;

-- Each installation contributes to one row in each directory window.
-- Keep installations with activity reported under the earlier notice unassigned.
-- A report or snapshot that does not say whether auth is required (a build from before the
-- field) is attributed by its reported domain; only one that says auth is off stays unassigned.
CREATE OR REPLACE VIEW loom_product_analytics.loom_adoption_installation_domains AS
WITH
    toDate(now('UTC')) AS today_utc,
    ['gmail.com', 'googlemail.com', 'hotmail.com', 'outlook.com', 'live.com', 'msn.com',
     'yahoo.com', 'ymail.com', 'rocketmail.com', 'icloud.com', 'me.com', 'mac.com', 'aol.com',
     'proton.me', 'protonmail.com', 'pm.me', 'gmx.com', 'gmx.de', 'mail.com', 'fastmail.com',
     'hey.com', 'yandex.com', 'yandex.ru', 'qq.com', '163.com', '126.com'] AS personal_domains
SELECT
    activity.* EXCEPT (last_auth_required, unassigned_activity),
    if(unassigned_reason = '', ifNull(candidate.domain, ''), '-') AS domain,
    multiIf(NOT ifNull(activity.last_auth_required, true) OR activity.unassigned_activity, 'ineligible_activity',
            notEmpty(candidate.domain), '',
            candidate.has_reported_domain, 'ambiguous_domain',
            'no_reported_domain') AS unassigned_reason
FROM (
    SELECT *, range_days,
           argMaxIf(auth_required, reported_at, day >= today_utc - range_days) OVER window_scope AS last_auth_required,
           countIf(day >= today_utc - range_days AND successful_requests > 0 AND NOT installation_scope)
               OVER window_scope > 0 AS unassigned_activity
    FROM loom_product_analytics.loom_adoption_installation_activity
    ARRAY JOIN [30, 90, 365] AS range_days
    WHERE day < today_utc
    WINDOW window_scope AS (PARTITION BY installation_id, range_days)
) AS activity
LEFT JOIN (
    SELECT installation_id, range_days,
           multiIf(length(companies) = 1, companies[1],
                   empty(companies) AND length(reported) = 1, reported[1], '') AS domain,
           notEmpty(reported) AS has_reported_domain
    FROM (
        SELECT installation_id, range_days,
               groupUniqArrayIf(2)(domain, domain NOT IN personal_domains) AS companies,
               groupUniqArray(2)(domain) AS reported
        FROM loom_product_analytics.loom_adoption_disclosed_domain_daily
        ARRAY JOIN [30, 90, 365] AS range_days
        WHERE day >= today_utc - range_days AND day < today_utc
        GROUP BY installation_id, range_days
    )
) AS candidate USING (installation_id, range_days);

CREATE OR REPLACE VIEW loom_product_analytics.loom_adoption_unassigned_reasons
SQL SECURITY DEFINER AS
SELECT range_days, unassigned_reason AS reason, uniqExact(installation_id) AS active_installations,
       sum(activity.successful_requests) AS successful_requests
FROM loom_product_analytics.loom_adoption_installation_domains AS activity
WHERE day >= toDate(now('UTC')) - range_days AND activity.successful_requests > 0 AND unassigned_reason != ''
GROUP BY range_days, unassigned_reason;

CREATE OR REPLACE VIEW loom_product_analytics.public_adoption_domain_accounts
SQL SECURITY DEFINER AS
WITH
    toDate(now('UTC')) AS today_utc,
    -- Each installation contributes its latest signed-up user count in the window,
    -- falling back to contact addresses from its latest complete day that names any.
    measured AS (
        SELECT installation_id, range_days,
               coalesce(argMaxOrNullIf(registered_users, day, isNotNull(registered_users)),
                        argMaxOrNullIf(contact_users, day, isNotNull(contact_users))) AS installation_users
        FROM loom_product_analytics.loom_external_adoption_daily
        ARRAY JOIN [30, 90, 365] AS range_days
        WHERE day >= today_utc - range_days AND day < today_utc
        GROUP BY installation_id, range_days
    ),
    installation_activity AS (
        SELECT activity.domain AS domain, activity.range_days AS range_days,
               activity.installation_id AS installation_id,
               any(measured.installation_users) AS users,
               sumIf(activity.successful_requests, activity.day >= today_utc - activity.range_days) AS requests,
               min(activity.day) AS first_seen,
               max(activity.day) AS last_seen,
               argMax(activity.reported_at, activity.day) AS last_reported_at,
               argMax(tuple(loom_version, (clickhouse_hosting, clickhouse_version),
                   (postgres_hosting, postgres_version)), activity.day) AS versions
        FROM loom_product_analytics.loom_adoption_installation_domains AS activity
        LEFT JOIN measured USING (installation_id, range_days)
        WHERE activity.successful_requests > 0 AND (activity.domain = '-' OR activity.installation_scope)
        GROUP BY activity.domain, activity.range_days, activity.installation_id
    ),
    installation.requests > 0 AS is_active
SELECT
    domain,
    range_days,
    sumOrNullIf(installation.users, is_active) AS active_accounts,
    if(isNull(active_accounts), NULL, today_utc - 1) AS day,
    countIf(is_active AND isNotNull(installation.users)) AS account_reporting_installations,
    sum(installation.requests) AS successful_requests,
    countIf(is_active) AS active_installations,
    argMaxOrNullIf(installation.versions.1,
        (installation.last_seen, installation.last_reported_at, installation.installation_id), is_active) AS loom_version,
    arraySort(groupUniqArrayIf(installation.versions.2, is_active)) AS clickhouse_versions,
    arraySort(groupUniqArrayIf(installation.versions.3,
        is_active AND installation.versions.3 != ('', ''))) AS postgres_versions,
    min(installation.first_seen) AS first_seen,
    maxOrNullIf(installation.last_seen, is_active) AS last_seen,
    -- Unassigned activity can include reports from before the domain-sharing notice.
    arraySort(entry -> (-toInt128(entry.successful_requests), entry),
        groupArrayIf(CAST((installation.users, installation.requests, installation.versions.1,
            installation.versions.2, installation.versions.3, installation.first_seen, installation.last_seen),
            'Tuple(active_accounts Nullable(UInt64), successful_requests UInt64, loom_version String,
                clickhouse Tuple(String, String), postgres Tuple(String, String), first_seen Date, last_seen Date)'),
            is_active AND domain != '-')) AS installations
FROM installation_activity AS installation
GROUP BY domain, range_days
HAVING successful_requests > 0;

CREATE OR REPLACE VIEW loom_product_analytics.public_adoption_domains
SQL SECURITY DEFINER AS
SELECT domain FROM loom_product_analytics.public_adoption_domain_accounts WHERE range_days = 90;

CREATE OR REPLACE VIEW loom_product_analytics.loom_adoption_assigned_domain_activity AS
WITH toDate(now('UTC')) AS today_utc
SELECT
    range_days,
    grain,
    multiIf(grain = 'day', day, grain = 'week', toStartOfWeek(day, 1), toStartOfMonth(day)) AS period,
    multiIf(grain = 'day', addDays(period, 1), grain = 'week', addWeeks(period, 1), addMonths(period, 1)) AS period_end,
    uniqExactIf(domain, activity.successful_requests > 0 AND domain != '-') AS companies,
    uniqExact(day) AS days_reported,
    uniqExactIf(day, day_complete) AS complete_days_reported
FROM loom_product_analytics.loom_adoption_installation_domains AS activity
ARRAY JOIN ['day', 'week', 'month'] AS grain
WHERE day >= today_utc - range_days AND day < today_utc
GROUP BY range_days, grain, period;

CREATE OR REPLACE VIEW loom_product_analytics.public_adoption_domain_directories
SQL SECURITY DEFINER AS
SELECT directory.range_days AS range_days, directory.domains AS domains, trends.active_domain_trends AS active_domain_trends
FROM (
    SELECT range_days,
           arrayMap(entry -> entry.4, arraySort(arrayFilter(entry -> entry.1 = range_days, ranked))) AS domains
    FROM (
        SELECT groupArray((range_days, domain = '-', -toInt128(successful_requests), domain)) AS ranked
        FROM loom_product_analytics.public_adoption_domain_accounts
    )
    ARRAY JOIN [30, 90, 365] AS range_days
) AS directory
LEFT JOIN (
    SELECT range_days,
           groupArray(formatRowNoNewline('JSONEachRow', grain, period, period_end, companies,
               days_reported, complete_days_reported)) AS active_domain_trends
    FROM loom_product_analytics.loom_adoption_assigned_domain_activity
    GROUP BY range_days
) AS trends USING (range_days)
SETTINGS join_use_nulls = 0;

CREATE OR REPLACE VIEW loom_product_analytics.public_adoption_company_activity
SQL SECURITY DEFINER AS
WITH toDate(now('UTC')) AS today_utc
SELECT
    range_days,
    grain,
    multiIf(grain = 'day', day, grain = 'week', toStartOfWeek(day, 1), toStartOfMonth(day)) AS period,
    multiIf(grain = 'day', addDays(period, 1), grain = 'week', addWeeks(period, 1), addMonths(period, 1)) AS period_end,
    uniqExactIf(domain, disclosed_requests > 0) AS companies,
    uniqExact(day) AS days_reported,
    uniqExactIf(day, day_windows = 3) AS complete_days_reported
FROM (
    SELECT *, arrayJoin([30, 90, 365]) AS range_days
    FROM (
        SELECT day, domain, disclosed_requests, groupBitOr(disclosed_windows) OVER (PARTITION BY day) AS day_windows
        FROM loom_product_analytics.loom_adoption_domain_daily
        WHERE disclosure_reports AND day >= today_utc - 365 AND day < today_utc
    )
)
ARRAY JOIN ['day', 'week', 'month'] AS grain
WHERE day >= today_utc - range_days
GROUP BY range_days, grain, period;

-- The public website reads these aggregate views with a separate read-only user.
CREATE OR REPLACE VIEW loom_product_analytics.public_adoption_totals
SQL SECURITY DEFINER AS
WITH toDate(now('UTC')) AS today_utc
SELECT
    range_days,
    arrayJoin(multiIf(
        daily.day = today_utc, ['current'],
        daily.day >= today_utc - range_days, ['current', 'current_complete'],
        ['previous_complete']
    )) AS comparison,
    uniqExactIf(daily.day, daily.day < today_utc) AS days_reported,
    max(daily.day) AS last_reported,
    uniqExact(daily.installation_id) AS reporting,
    uniqExactIf(daily.installation_id, daily.successful_requests > 0) AS active,
    sum(daily.successful_requests) AS operations,
    sum(ifNull(attributed.operations, 0)) AS attributed_operations,
    sum(daily.requests) AS requests,
    sum(daily.server_errors) AS server_errors,
    quantileExactOrNullIf(0.5)(daily.total_namespaces, daily.successful_requests > 0) AS median_total_namespaces,
    quantileExactOrNullIf(0.5)(daily.active_orgs, daily.successful_requests > 0) AS median_active_orgs,
    quantileExactOrNullIf(0.5)(daily.active_namespaces, daily.successful_requests > 0) AS median_namespaces,
    quantileExactOrNullIf(0.5)(daily.active_agents, daily.successful_requests > 0) AS median_agents,
    quantileExactOrNullIf(0.5)(daily.active_sessions, daily.successful_requests > 0) AS median_sessions,
    sum(daily.memory_requests) AS memory_requests,
    sum(daily.code_requests) AS code_requests,
    sum(daily.knowledge_requests) AS knowledge_requests,
    sum(daily.conversation_requests) AS conversation_requests,
    sum(daily.tracker_requests) AS tracker_requests,
    sum(daily.task_requests) AS task_requests,
    sum(daily.mcp_requests) AS mcp_requests,
    sum(daily.http_requests) AS http_requests,
    sum(daily.llm_calls) AS llm_calls,
    sum(daily.input_tokens) AS input_tokens,
    sum(daily.output_tokens) AS output_tokens,
    sum(daily.embedding_tokens) AS embedding_tokens
FROM loom_product_analytics.loom_external_adoption_daily AS daily
LEFT JOIN (
    WITH
        schema_version = 3 AND window_end = toDateTime(day + 1, 'UTC')
            AND daily_successful_requests IS NOT NULL AS complete_day,
        arraySum(item -> item.successful_requests, user_domains) AS disclosed_requests
    SELECT
        day,
        installation_id,
        coalesce(maxOrNullIf(disclosed_requests, complete_day),
                 sumIf(disclosed_requests, schema_version = 2)) AS operations
    FROM loom_product_analytics.loom_external_adoption_windows
    WHERE day BETWEEN today_utc - 730 AND today_utc AND schema_version IN (2, 3)
    GROUP BY day, installation_id
) AS attributed USING (day, installation_id)
ARRAY JOIN [30, 90, 365] AS range_days
WHERE daily.day >= today_utc - 2 * range_days AND daily.day <= today_utc
GROUP BY range_days, comparison;

CREATE OR REPLACE VIEW loom_product_analytics.public_adoption_versions
SQL SECURITY DEFINER AS
-- Keep the saved Query API's sort field during a warehouse rollout.
WITH toDate(now('UTC')) AS today_utc
SELECT range_days, loom_version, clickhouse_version,
       count() AS active_installations, active_installations AS installations
FROM (
    SELECT range_days, installation_id,
           argMax(loom_version, day) AS loom_version,
           argMax(clickhouse_version, day) AS clickhouse_version
    FROM loom_product_analytics.loom_external_adoption_daily
    ARRAY JOIN [30, 90, 365] AS range_days
    WHERE day >= today_utc - range_days AND day < today_utc AND successful_requests > 0
    GROUP BY range_days, installation_id
)
GROUP BY range_days, loom_version, clickhouse_version;

CREATE OR REPLACE VIEW loom_product_analytics.public_adoption_first_observation
SQL SECURITY DEFINER AS
SELECT day, loom_version, clickhouse_version
FROM loom_product_analytics.loom_external_adoption_windows
ORDER BY window_start, installation_id
LIMIT 1;

CREATE VIEW IF NOT EXISTS loom_product_analytics.public_adoption_retention
SQL SECURITY DEFINER AS
WITH
    toStartOfWeek(toDate(now('UTC')), 1) AS current_week,
    activity AS (
        SELECT installation_id, toStartOfWeek(day, 1) AS week
        FROM loom_product_analytics.loom_external_adoption_daily
        WHERE day < current_week AND successful_requests > 0
        GROUP BY installation_id, week
    ),
    first_seen AS (
        SELECT installation_id, min(week) AS first_week FROM activity GROUP BY installation_id
    ),
    observations AS (
        SELECT installation_id, first_week, age, first_week + toIntervalWeek(age) AS observed_week
        FROM first_seen
        ARRAY JOIN range(1, 5) AS age
        WHERE first_week >= current_week - INTERVAL 13 WEEK AND observed_week < current_week
    )
SELECT observations.age AS age, count() AS eligible, countIf(activity.week IS NOT NULL) AS active
FROM observations
LEFT JOIN activity
    ON observations.installation_id = activity.installation_id
    AND observations.observed_week = activity.week
GROUP BY observations.age
SETTINGS join_use_nulls = 1;

CREATE OR REPLACE VIEW loom_product_analytics.public_oss_adoption
SQL SECURITY DEFINER AS
SELECT day, source, artifact, metric, value
FROM loom_product_analytics.loom_oss_metrics_daily
WHERE day >= toDate(now('UTC')) - 730 AND day < toDate(now('UTC'))
  AND (metric = 'sdk_downloads' OR day >= toDate(now('UTC')) - 400)
  AND (source, artifact, metric) IN (
      ('github', 'ClickHouse/loom', 'stars'),
      ('github', 'ClickHouse/loom', 'forks'),
      ('github', 'ClickHouse/loom', 'release_asset_downloads_total'),
      ('pypi', 'clickhouse-loom', 'sdk_downloads'),
      ('npm', '@clickhouse/loom', 'sdk_downloads'),
      ('crates.io', 'clickhouse-loom', 'sdk_downloads'),
      ('ghcr', 'ghcr.io/clickhouse/loom', 'container_pulls_total')
  );

-- Count an installation once at its first successful request in retained reports.
CREATE OR REPLACE VIEW loom_product_analytics.public_adoption_growth
SQL SECURITY DEFINER AS
WITH toDate(now('UTC')) AS today_utc
SELECT
    grain,
    period,
    multiIf(grain = 'day', addDays(period, 1), grain = 'week', addWeeks(period, 1), addMonths(period, 1)) AS period_end,
    first_active,
    sum(first_active) OVER (PARTITION BY grain ORDER BY period ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW)
        AS cumulative_active
FROM (
    SELECT
        grain,
        multiIf(grain = 'day', observed_day, grain = 'week', toStartOfWeek(observed_day, 1), toStartOfMonth(observed_day)) AS period,
        countIf(observed_day = first_active_day) AS first_active
    FROM (
        SELECT
            minOrNullIf(day, successful_requests > 0) AS first_active_day,
            groupArray(day) AS report_days
        FROM loom_product_analytics.loom_external_adoption_daily
        WHERE day < today_utc
        GROUP BY installation_id
    )
    ARRAY JOIN report_days AS observed_day
    ARRAY JOIN ['day', 'week', 'month'] AS grain
    GROUP BY grain, period
);

CREATE OR REPLACE VIEW loom_product_analytics.public_adoption_activity
SQL SECURITY DEFINER AS
WITH
    toDate(now('UTC')) AS today_utc,
    (SELECT minOrNull(day)
     FROM loom_product_analytics.loom_external_adoption_daily WHERE day < today_utc) AS first_report
SELECT
    range_days,
    grain,
    multiIf(grain = 'day', day, grain = 'week', toStartOfWeek(day, 1), toStartOfMonth(day)) AS period,
    uniqExact(installation_id) AS reporting,
    uniqExactIf(installation_id, successful_requests > 0) AS active,
    sum(successful_requests) AS operations,
    uniqExact(day) AS days_reported,
    uniqExactIf(day, day_windows = 3) AS complete_days_reported,
    multiIf(grain = 'day', addDays(period, 1), grain = 'week', addWeeks(period, 1), addMonths(period, 1)) AS period_end,
    period >= first_report AS forecast_eligible,
    sum(requests) AS requests,
    sum(server_errors) AS server_errors,
    sum(memory_requests) AS memory_requests,
    sum(code_requests) AS code_requests,
    sum(knowledge_requests) AS knowledge_requests,
    sum(conversation_requests) AS conversation_requests,
    sum(tracker_requests) AS tracker_requests,
    sum(task_requests) AS task_requests,
    sum(mcp_requests) AS mcp_requests,
    sum(http_requests) AS http_requests,
    sum(llm_calls) AS llm_calls,
    sum(input_tokens) AS input_tokens,
    sum(output_tokens) AS output_tokens,
    sum(embedding_tokens) AS embedding_tokens,
    quantileExactOrNullIf(0.5)(total_namespaces, successful_requests > 0) AS median_total_namespaces,
    quantileExactOrNullIf(0.5)(active_orgs, successful_requests > 0) AS median_active_orgs,
    quantileExactOrNullIf(0.5)(active_namespaces, successful_requests > 0) AS median_namespaces,
    quantileExactOrNullIf(0.5)(active_agents, successful_requests > 0) AS median_agents,
    quantileExactOrNullIf(0.5)(active_sessions, successful_requests > 0) AS median_sessions,
    maxOrNull(daily_active_accounts) AS active_accounts,
    uniqExactIf(day, daily_active_accounts IS NOT NULL) AS accounts_days_reported,
    argMaxIf(daily_account_installations, tuple(daily_active_accounts, day), daily_active_accounts IS NOT NULL)
        AS account_reporting_installations,
    maxOrNull(daily_serving_processes) AS serving_processes,
    uniqExactIf(day, daily_serving_processes IS NOT NULL) AS processes_days_reported,
    argMaxIf(daily_process_installations, tuple(daily_serving_processes, day), daily_serving_processes IS NOT NULL)
        AS process_reporting_installations
FROM (
    SELECT *, arrayJoin([30, 90, 365]) AS range_days
    FROM (
        SELECT
            *,
            groupBitOr(report_windows) OVER (PARTITION BY day) AS day_windows,
            sumOrNull(active_accounts) OVER (PARTITION BY day) AS daily_active_accounts,
            count(active_accounts) OVER (PARTITION BY day) AS daily_account_installations,
            sumOrNull(serving_processes) OVER (PARTITION BY day) AS daily_serving_processes,
            count(serving_processes) OVER (PARTITION BY day) AS daily_process_installations
        FROM loom_product_analytics.loom_external_adoption_daily
        WHERE day >= today_utc - 365 AND day < today_utc
    )
)
ARRAY JOIN ['day', 'week', 'month'] AS grain
WHERE day >= today_utc - range_days
GROUP BY range_days, grain, period;

CREATE OR REPLACE VIEW loom_product_analytics.public_adoption_lifecycle
SQL SECURITY DEFINER AS
WITH
    toDate(now('UTC')) AS today_utc,
    report_coverage AS (
        SELECT
            day, window_start, schema_version,
            schema_version = 3 AND window_end = toDateTime(day + 1, 'UTC')
                AND daily_successful_requests IS NOT NULL AS complete_day
        FROM loom_product_analytics.loom_external_adoption_windows
        WHERE day >= today_utc - 400 AND day < today_utc
    ),
    complete_periods AS (
        SELECT
            entity, grain,
            if(grain = 'week', toStartOfWeek(day, 1), toStartOfMonth(day)) AS bucket,
            if(grain = 'week', addWeeks(bucket, 1), addMonths(bucket, 1)) AS next_bucket
        FROM report_coverage
        ARRAY JOIN if(schema_version = 2 OR complete_day, ['deployment', 'domain'], ['deployment']) AS entity
        ARRAY JOIN ['week', 'month'] AS grain
        GROUP BY entity, grain, bucket
        HAVING next_bucket <= today_utc
            AND uniqExactArray(if(complete_day, [toDateTime(day, 'UTC'), window_start], [window_start]))
                = 2 * dateDiff('day', bucket, next_bucket)
    ),
    comparable_periods AS (
        SELECT entity, grain, bucket
        FROM (
            SELECT entity, grain, bucket, lagInFrame(next_bucket) OVER (
                PARTITION BY entity, grain ORDER BY bucket
                ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW
            ) AS previous_end
            FROM complete_periods
        )
        WHERE previous_end = bucket AND bucket >= today_utc - 365
    ),
    entity_activity AS (
        SELECT 'deployment' AS entity, installation_id AS identity, day, successful_requests AS requests
        FROM loom_product_analytics.loom_external_adoption_daily
        UNION ALL
        SELECT 'domain' AS entity, domain AS identity, day, sum(disclosed_requests) AS requests
        FROM loom_product_analytics.loom_adoption_domain_daily
        WHERE disclosed_requests > 0
        GROUP BY domain, day
    ),
    active_periods AS (
        SELECT
            entity, identity, grain, min_requests,
            if(grain = 'week', toStartOfWeek(day, 1), toStartOfMonth(day)) AS period
        FROM entity_activity
        ARRAY JOIN ['week', 'month'] AS grain
        ARRAY JOIN [0, 50000, 1000000] AS min_requests
        WHERE day < today_utc
        GROUP BY entity, identity, grain, min_requests, period
        HAVING sum(requests) > if(grain = 'week', intDiv(min_requests * 7, 30), min_requests)
           AND if(grain = 'week', addWeeks(period, 1), addMonths(period, 1)) <= today_utc
    ),
    transitions AS (
        SELECT
            entity, grain, min_requests, period,
            lagInFrame(period) OVER ordered AS previous,
            leadInFrame(period) OVER ordered AS following,
            if(grain = 'week', addWeeks(period, -1), addMonths(period, -1)) AS previous_period,
            if(grain = 'week', addWeeks(period, 1), addMonths(period, 1)) AS next_period
        FROM active_periods
        WINDOW ordered AS (
            PARTITION BY entity, identity, grain, min_requests ORDER BY period
            ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED FOLLOWING
        )
    ),
    counts AS (
        SELECT
            entity, grain, min_requests,
            if(state = 'inactive', next_period, period) AS bucket,
            countIf(state = 'new') AS new,
            countIf(state = 'retained') AS retained,
            countIf(state = 'reactivated') AS reactivated,
            countIf(state = 'inactive') AS inactive
        FROM transitions
        ARRAY JOIN arrayConcat(
            [multiIf(previous = toDate(0), 'new', previous = previous_period, 'retained', 'reactivated')],
            if(following != next_period, ['inactive'], [])
        ) AS state
        WHERE bucket >= today_utc - 365
        GROUP BY entity, grain, min_requests, bucket
    )
SELECT periods.entity, periods.grain, periods.min_requests, periods.bucket,
       ifNull(counts.new, 0) AS new,
       ifNull(counts.retained, 0) AS retained,
       ifNull(counts.reactivated, 0) AS reactivated,
       ifNull(counts.inactive, 0) AS inactive,
       toUInt8(1) AS complete_coverage
FROM (
    SELECT grain, bucket, entity, min_requests FROM comparable_periods
    ARRAY JOIN [0, 50000, 1000000] AS min_requests
) AS periods
LEFT JOIN counts USING (entity, grain, min_requests, bucket);
