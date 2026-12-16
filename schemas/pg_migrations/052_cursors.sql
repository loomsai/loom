-- A consumer's position or state in Postgres mode, one head a key: server/core/pg_cursors.py.
-- The first consumer is a document source's sync state (`knowledge_source`), whose rows
-- name the registry source id they were written for, beside the knowledge_heads it feeds.
-- `detail` is the JSON text the writer sends, not jsonb: it carries upstream strings,
-- whose NUL and lone surrogate escapes jsonb refuses. No memory or document content.
CREATE TABLE IF NOT EXISTS loom.cursors (
    org text COLLATE "C" NOT NULL,
    consumer text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    scope text COLLATE "C" NOT NULL,
    source_id text COLLATE "C" NOT NULL DEFAULT '',
    value text NOT NULL DEFAULT '',
    detail text NOT NULL DEFAULT '',
    status text NOT NULL DEFAULT '',
    last_synced_at timestamptz,
    verified_gap_s bigint,
    updated_at timestamptz NOT NULL DEFAULT now(),
    PRIMARY KEY (org, consumer, namespace, scope)
) WITH (fillfactor = 80);

-- The entries of a head's maps keyed by document, one row an entry: `entry` is the hex
-- SHA-256 of the entry's JSON key, `member` its JSON member text (`"key":value`). A write
-- changes only the entries that changed, so its WAL follows the documents a turn touched.
CREATE TABLE IF NOT EXISTS loom.cursor_entries (
    org text COLLATE "C" NOT NULL,
    consumer text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    scope text COLLATE "C" NOT NULL,
    map text COLLATE "C" NOT NULL,
    entry text COLLATE "C" NOT NULL,
    member text NOT NULL,
    PRIMARY KEY (org, consumer, namespace, scope, map, entry)
) WITH (fillfactor = 90);
