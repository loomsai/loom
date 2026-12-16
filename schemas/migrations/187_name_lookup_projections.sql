-- The name-in-use lookup reads one tenant's rows of the three state tables not sorted
-- by (org, namespace). `loom.sso_links` is sorted by email, `loom.sql_access` by SQL
-- user and `loom.erasure_requests` by id, so a lookup filtered on the name read every
-- tenant's rows of each. Each gets a copy of its parts' key columns sorted by the name:
-- the lookup reads the keys of one name from it, then those keys' versions through the
-- table's own key, so a row a merge has not folded yet answers as it does to every
-- other read (`namespace_census.STATE_TABLES`, docs/architecture/security.md).
--
-- The two settings come first: a ReplacingMergeTree refuses a projection without
-- `deduplicate_merge_projection_mode`, and a lightweight delete is refused on a table
-- with a projection without `lightweight_mutation_projection_mode`. `rebuild` keeps
-- the projection equal to the rows a merge or a delete leaves.
--
-- MATERIALIZE writes the projection into the parts stored before this file; parts
-- written after ADD carry it from their insert. Every statement can run again.
ALTER TABLE loom.sso_links
    MODIFY SETTING deduplicate_merge_projection_mode = 'rebuild',
                   lightweight_mutation_projection_mode = 'rebuild';

ALTER TABLE loom.sso_links ADD PROJECTION IF NOT EXISTS by_namespace
(
    SELECT org, namespace, email
    ORDER BY org, namespace, email
);

ALTER TABLE loom.sso_links MATERIALIZE PROJECTION by_namespace;

ALTER TABLE loom.sql_access
    MODIFY SETTING deduplicate_merge_projection_mode = 'rebuild',
                   lightweight_mutation_projection_mode = 'rebuild';

ALTER TABLE loom.sql_access ADD PROJECTION IF NOT EXISTS by_namespace
(
    SELECT org, namespace, user_name
    ORDER BY org, namespace, user_name
);

ALTER TABLE loom.sql_access MATERIALIZE PROJECTION by_namespace;

ALTER TABLE loom.erasure_requests
    MODIFY SETTING deduplicate_merge_projection_mode = 'rebuild',
                   lightweight_mutation_projection_mode = 'rebuild';

ALTER TABLE loom.erasure_requests ADD PROJECTION IF NOT EXISTS by_scope
(
    SELECT org, scope_type, scope_value, id
    ORDER BY org, scope_type, scope_value, id
);

ALTER TABLE loom.erasure_requests MATERIALIZE PROJECTION by_scope;
