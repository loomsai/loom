-- loom:online-index loom.knowledge_sources_assigned_walk_any ON loom.knowledge_sources (org_cursor, namespace, name) WHERE active AND credential_mode = 'worker' AND (access = 'namespace' OR access = 'mirrored') AND worker_subject <> ''
CREATE INDEX CONCURRENTLY knowledge_sources_assigned_walk_any ON loom.knowledge_sources
USING btree (org_cursor, namespace, name)
WHERE active AND credential_mode = 'worker' AND (access = 'namespace' OR access = 'mirrored') AND worker_subject <> '';
