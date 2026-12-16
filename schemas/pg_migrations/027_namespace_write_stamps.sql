-- When each namespace last received ClickHouse rows, on the Postgres clock every
-- replica shares (`server/core/write_stamps.py`): raised before the commit of each clear
-- of a searched delivery and of each transaction that holds a direct ClickHouse write,
-- never lowered. It is kept for a search to decide whether its legs read sequentially.
CREATE TABLE IF NOT EXISTS loom.namespace_write_stamps (
    org text COLLATE "C" NOT NULL,
    namespace text COLLATE "C" NOT NULL,
    stamp timestamptz NOT NULL,
    PRIMARY KEY (org, namespace)
) WITH (fillfactor = 90);
