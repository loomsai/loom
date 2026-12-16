-- Who protected a document against agents' writes
-- (docs/features/living-documents.md#protected-documents).
-- loom.documents.protected_by: the person ('human:<subject>') who protected the document, ''
-- when it is not protected; protected_at, protected_channel: when, and through which client
-- (dashboard, cli, http). Every write carries the three from the row it replaces, so mirror
-- passes, syncs, deletes, moves and restores keep them. Under the ClickHouse authority a
-- build that predates the columns keeps them through server/core/rmt_carry.py; under the
-- Postgres authority its heads do not (docs/architecture/rolling-upgrades.md, rule 285).
-- loom.document_rules.protected_prefixes: each protected address prefix of a namespace with
-- the person who set it and when; the prefix '' covers every document there. Addresses and
-- principals, no document text.
ALTER TABLE loom.documents
    ADD COLUMN IF NOT EXISTS `protected_by` String DEFAULT '',
    ADD COLUMN IF NOT EXISTS `protected_at` Nullable(DateTime64(3)) DEFAULT NULL,
    ADD COLUMN IF NOT EXISTS `protected_channel` LowCardinality(String) DEFAULT '';

ALTER TABLE loom.document_rules
    ADD COLUMN IF NOT EXISTS `protected_prefixes`
        Array(Tuple(prefix String, set_by String, set_at DateTime64(3))) DEFAULT [];
