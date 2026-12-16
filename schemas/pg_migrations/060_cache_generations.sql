-- One counter per (org, kind) of change a process cache keeps, under the Postgres
-- authority: a change bumps its row in its own transaction and announces it on the
-- `loom_generation` channel once that commits (server/core/pg_generations.py), and each web
-- process listens and reads every row when its session opens (server/core/pg_listen.py).
-- Kinds: `grants`, `groups`, `collections` and `namespaces`. No content: an org, a kind and
-- a number. Org deletion keeps the rows, so a generation never climbs back to a value a
-- process has seen.
CREATE TABLE IF NOT EXISTS loom.cache_generations (
    org text COLLATE "C" NOT NULL,
    kind text COLLATE "C" NOT NULL,
    generation bigint NOT NULL DEFAULT 0,
    PRIMARY KEY (org, kind)
) WITH (fillfactor = 90);
