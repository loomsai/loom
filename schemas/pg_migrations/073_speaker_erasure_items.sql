-- A speaker erasure's write-ahead lists under the Postgres authority
-- (server/erasure/store/speaker_items.py): written before ClickHouse's
-- loom.speaker_erasure_items, read as the union, so a replay after a restore of either
-- store finds the lists in the other. Addresses, revisions and decision keys, no text.
-- Deleted with its ledger row (the LOOM_ERASURE_LEDGER_DAYS sweep cascades).
CREATE TABLE IF NOT EXISTS loom.speaker_erasure_items (
    org text COLLATE "C" NOT NULL,
    erasure_id uuid NOT NULL,
    kind text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    key text COLLATE "C" NOT NULL,
    value text NOT NULL DEFAULT '',
    PRIMARY KEY (org, erasure_id, kind, namespace, key),
    FOREIGN KEY (org, erasure_id) REFERENCES loom.erasure_ledger (org, id) ON DELETE CASCADE
);
