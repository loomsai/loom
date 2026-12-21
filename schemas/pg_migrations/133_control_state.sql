-- Versioned control state (server/core/control_state.py), the Postgres authority's backend: one
-- JSON document per key, changed by compare-and-set. `key` names the feature that owns the
-- document and its subject (`<feature>:<subject>`); `body` is the feature's whole control state
-- for the subject; `rev` is the document's version, raised by one in the statement that
-- replaces `body` and tested in its WHERE (`UPDATE … WHERE key = $1 AND rev = $2 AND gen = $3`),
-- so of two writers that read one value one lands and `rev` is the fence a reader waits on,
-- never a clock; `gen` is the document's incarnation, a random hex set at create and carried
-- unchanged by every compare-and-set; a delete removes the row, and a key created again has a
-- new `gen` at revision 1; `by` is a nonce of the write that made the value. The ClickHouse
-- authority keeps the same documents in the KeeperMap table `loom.control_state`; the table
-- knows no feature.
CREATE TABLE IF NOT EXISTS loom.control_state (
    key text COLLATE "C" PRIMARY KEY,
    rev bigint NOT NULL DEFAULT 1,
    by text NOT NULL DEFAULT '',
    gen text NOT NULL DEFAULT '',
    body jsonb NOT NULL
) WITH (fillfactor = 80);
