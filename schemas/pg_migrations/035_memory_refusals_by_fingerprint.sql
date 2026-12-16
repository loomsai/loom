-- loom:online-index loom.memory_refusals_by_fingerprint ON loom.memory_refusals (org, scope_kind, scope_value, kind, units, digest)
CREATE INDEX CONCURRENTLY memory_refusals_by_fingerprint ON loom.memory_refusals
USING btree (org COLLATE "C", scope_kind COLLATE "C", scope_value COLLATE "C", kind COLLATE "C", units, digest COLLATE "C");
