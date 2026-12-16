-- The runs view of the SQL surface: one row for each run of a namespace the SQL user
-- was granted, read from the run ledger. It carries the run's identity, status, times
-- and grade and the number of memory keys the run reported; no goal, request, expected
-- outcome, response, metadata, memory key, grade reason or grade reference. The scope
-- and the excluded namespaces are those of every sql_v1 view.

CREATE VIEW IF NOT EXISTS loom.sql_v1_runs
DEFINER = CURRENT_USER SQL SECURITY DEFINER
AS
WITH scope AS
(
    SELECT org, namespace FROM loom.sql_access FINAL
    WHERE user_name = currentUser() AND granted
),
restricted AS
(
    SELECT org, namespace FROM loom.namespaces FINAL WHERE classification = 'restricted'
    UNION ALL
    SELECT org, namespace FROM loom.code_repos FINAL WHERE classification = 'restricted'
)
SELECT org, namespace, run_id, agent, user_id, session_id, status,
       started_at, completed_at, grade, graded_at,
       length(memories_used) AS memories_reported
FROM loom.agent_runs FINAL
WHERE ((org, namespace) IN (SELECT org, namespace FROM scope)
       OR org IN (SELECT org FROM scope WHERE namespace = '*')
       OR (SELECT count() FROM scope WHERE org = '*') > 0)
  AND (org, namespace) NOT IN (SELECT org, namespace FROM restricted)
  AND NOT match(namespace, '^(acl|crs)-[0-9a-f]{24}$');
