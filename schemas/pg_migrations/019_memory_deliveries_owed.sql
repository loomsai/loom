-- loom:online-index loom.memory_deliveries_owed ON loom.memory_deliveries (org, namespace, seq) WHERE NOT settled AND lease_until <> 'infinity'
CREATE INDEX CONCURRENTLY memory_deliveries_owed ON loom.memory_deliveries
USING btree (org COLLATE "C", namespace COLLATE "C", seq)
WHERE NOT settled AND lease_until <> 'infinity';
