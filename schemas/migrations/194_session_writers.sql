-- The writer each raw turn belongs to, so a shared namespace with recording off shows a
-- member only their own sessions (docs/architecture/security.md, "Session reach").
-- `writer` is session_owner() (server/memory/app/provenance.py) at write time: the person
-- for a sign-in session, a personal token or a root user token, else the token's own
-- `kind:subject`; on a deferred extraction replay, the value stored at enqueue. '' on rows
-- written before this file and by a build without it; no reader treats '' as anyone's.
ALTER TABLE loom.conversations
    ADD COLUMN IF NOT EXISTS writer LowCardinality(String) DEFAULT '';
ALTER TABLE loom.conversation_embeddings
    ADD COLUMN IF NOT EXISTS writer LowCardinality(String) DEFAULT '';
ALTER TABLE loom.memory_evidence
    ADD COLUMN IF NOT EXISTS writer LowCardinality(String) DEFAULT '';

-- When a build with this column last changed conversation_logging_enabled
-- (conversation.set_logging, or namespace.register changing the flag), in epoch
-- milliseconds; 0 = not changed by such a build. 0 alone does not mean "never set": a build
-- without the column writes 0 on every namespace.register, and every turn-off made before
-- this file left 0 (namespace.get's logging_never_set adds the audit check). An integer,
-- not a DateTime: clients compare it, and the driver shifts naive datetimes on insert.
ALTER TABLE loom.namespaces
    ADD COLUMN IF NOT EXISTS conversation_logging_set_at UInt64 DEFAULT 0;
