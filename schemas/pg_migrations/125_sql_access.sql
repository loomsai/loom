-- Which org and namespace each SQL user of the SQL surface reads, under the Postgres
-- authority (server/insights/store/sql_access.py): one row per (org, namespace, user_name),
-- copied once from the ClickHouse table of the same name by the upgrade's one-time step,
-- which leaves that table as it was. No ClickHouse copy is kept: the SQL surface's views
-- read the three views below through PostgreSQL-engine tables
-- (server/insights/app/sql_surface_pg.py). No content: user names, orgs, namespaces and
-- whether each is granted.
CREATE TABLE IF NOT EXISTS loom.sql_access (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    user_name text COLLATE "C" NOT NULL,
    granted boolean NOT NULL,
    updated_at timestamptz(3) NOT NULL DEFAULT now(),
    PRIMARY KEY (org, namespace, user_name)
);
-- Every source read is one user's: ClickHouse sends the caller's name as a filter.
CREATE INDEX IF NOT EXISTS sql_access_by_user ON loom.sql_access (user_name);

-- The SQL surface's sources, read by its own role and no other. A view reads its tables
-- with its owner's rights, so that role holds SELECT on these views alone.
CREATE OR REPLACE VIEW loom.sql_surface_scope AS
SELECT user_name, org, namespace FROM loom.sql_access WHERE granted;

-- The namespaces the directory or the code registry classifies restricted, of each org a
-- user's granted rows name, and every one for a user granted the whole deployment: the
-- views leave them out, and a namespace of another org fails the scope test anyway.
CREATE OR REPLACE VIEW loom.sql_surface_restricted AS
SELECT g.user_name, r.org, r.namespace
FROM (SELECT DISTINCT user_name, org FROM loom.sql_access WHERE granted AND org <> '*') AS g
JOIN (
    SELECT org, namespace FROM loom.namespaces WHERE classification = 'restricted'
    UNION ALL
    SELECT org, namespace FROM loom.code_repos WHERE classification = 'restricted'
) AS r ON r.org = g.org
UNION ALL
SELECT g.user_name, r.org, r.namespace
FROM (SELECT DISTINCT user_name FROM loom.sql_access WHERE granted AND org = '*') AS g
CROSS JOIN (
    SELECT org, namespace FROM loom.namespaces WHERE classification = 'restricted'
    UNION ALL
    SELECT org, namespace FROM loom.code_repos WHERE classification = 'restricted'
) AS r;

-- The session a reader opens, as Postgres sees it: whether it is TLS, from which address,
-- and the bounds its role sets (`loom doctor`'s link check).
CREATE OR REPLACE VIEW loom.sql_surface_link WITH (security_invoker = true) AS
SELECT s.ssl::text AS ssl,
       coalesce(s.version, '') AS version,
       coalesce(a.client_addr::text, '') AS client_addr,
       current_setting('statement_timeout') AS statement_timeout,
       coalesce(current_setting('transaction_timeout', true), '') AS transaction_timeout,
       current_setting('idle_in_transaction_session_timeout') AS idle_timeout
FROM pg_stat_ssl AS s
JOIN pg_stat_activity AS a USING (pid)
WHERE s.pid = pg_backend_pid();
