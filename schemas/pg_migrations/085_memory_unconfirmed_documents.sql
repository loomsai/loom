-- loom:online-index loom.memory_unconfirmed_documents ON loom.memory_unconfirmed (org, namespace, seq) WHERE tbl = 'memory_embeddings'
CREATE INDEX CONCURRENTLY memory_unconfirmed_documents ON loom.memory_unconfirmed
USING btree (org COLLATE "C", namespace COLLATE "C", seq)
WHERE tbl = 'memory_embeddings';
