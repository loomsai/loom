-- Session-scoped reads and deletes of raw evidence: the session erasure's count and delete
-- address (org, namespace, session_id) without the agent and user_id that precede
-- session_id in the sort key. Plugin rows have few agents and one user_id, where the key's
-- exclusion search prunes well; a namespace with many user_ids does not, and this index
-- keeps the read to the granules holding the session. Metadata only: merges build it into
-- the parts written before this file, which a read scans until then.
-- This file's number is SESSION_ERASURE_MIGRATION (server/erasure/domain/scopes.py): the
-- `session` erasure scope is written only once every live replica runs it.
ALTER TABLE loom.memory_evidence
    ADD INDEX IF NOT EXISTS session_id_bloom session_id
        TYPE bloom_filter(0.01) GRANULARITY 4;

-- A session delete's ledger rows leave 7 days after requested_at, which every checkpoint
-- of a saga repeats, so its versions expire together; other scopes keep 90 days. The
-- saga's audit rows are the lasting record. Merges apply the TTL: no part is rewritten
-- when the migration runs, and no session row exists before it.
ALTER TABLE loom.erasure_requests
    MODIFY TTL requested_at + toIntervalDay(90),
               requested_at + toIntervalDay(7) DELETE WHERE scope_type = 'session'
    SETTINGS materialize_ttl_after_modify = 0;
