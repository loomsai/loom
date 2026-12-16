-- loom:online-index loom.memory_refusals_by_anchor ON loom.memory_refusals (org, scope_kind, scope_value, digest, user_id, units) WHERE kind = 'anchor'
CREATE INDEX CONCURRENTLY memory_refusals_by_anchor ON loom.memory_refusals
USING btree (org COLLATE "C", scope_kind COLLATE "C", scope_value COLLATE "C", digest COLLATE "C", user_id COLLATE "C", units)
WHERE kind = 'anchor';
