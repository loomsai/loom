-- Schema checks: what a shared memory or a document of the namespace declares about a
-- registered source, one appended row per act (docs/architecture/schema-checks.md).
--
-- The newest `define` or `remove` row of a target says whether a check is attached and
-- what it declares: the source's registration name and the databases, tables, columns
-- and types its content depends on, bound to the content hash the definition was
-- written for. A `result` row records one run of a definition. No row is updated
-- outside erasure, so no read needs FINAL.
--
-- A target is a row the namespace shares, so user_id and session_id are '-' on every
-- row. `actor` stays out of the sort key: a user's erasure updates it in place, and a
-- key column takes no ALTER UPDATE. No TTL: a record a person made is kept until it is
-- erased.
--
-- Old builds neither read nor write the table. The server writes it only once every
-- live replica runs this migration, because an older replica's erasure has no step
-- for it.

CREATE TABLE IF NOT EXISTS loom.knowledge_schema_checks
(
    org            LowCardinality(String),
    namespace      LowCardinality(String),
    agent          LowCardinality(String) DEFAULT '-',  -- the memory row's agent; '-' for a document
    user_id        String DEFAULT '-',
    session_id     String DEFAULT '-',
    target_kind    LowCardinality(String),       -- 'memory' | 'document'
    target_key     String,                       -- the memory key, or the document's source_uri
    at             DateTime64(3, 'UTC'),         -- orders one target's rows
    event          LowCardinality(String),       -- 'define' | 'remove' | 'result'
    event_id       UUID,
    definition_id  UUID,                         -- define: its own event_id; remove, result: the definition named
    target_sha256  String DEFAULT '',            -- define: the content hash the definition binds
    target_version UInt64 DEFAULT 0,             -- define: the version that held that content
    source_name    String DEFAULT '',            -- define: the registration's name; never its credential
    source_id      UUID,                         -- result: the registration that was read
    objects        String DEFAULT '[]' CODEC(ZSTD(3)),  -- define: JSON list of {database, table, column, type}
    outcome        LowCardinality(String) DEFAULT '',   -- result
    reason         LowCardinality(String) DEFAULT '',   -- result
    ok_count       UInt16 DEFAULT 0,             -- result
    evidence       String DEFAULT '[]' CODEC(ZSTD(3)),  -- result
    actor          String,                       -- who wrote the row; '<erased>' after a user erasure
    source_class   LowCardinality(String)
)
ENGINE = MergeTree
ORDER BY (org, namespace, target_kind, target_key, agent, at)
SETTINGS non_replicated_deduplication_window = 1000;
