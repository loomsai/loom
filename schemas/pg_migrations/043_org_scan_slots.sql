-- An org's search scan slots, counted across the cell (server/core/scan_slots.py): each
-- org's own rows, `memory_search_org_vector_slots` of them, and under org '' the cell's
-- pool of `memory_search_cell_pool_slots` rows, which an org claims once its own are all
-- held (`holder_org` names the org holding a pool row). A row is held by one request while
-- its search statements run, until `held_until`. UNLOGGED: a crash or failover empties the
-- table, which frees every slot, and a claim that finds no row adds the org's rows and the
-- pool's again.
CREATE UNLOGGED TABLE IF NOT EXISTS loom.org_scan_slots (
    org text COLLATE "C" NOT NULL,
    slot integer NOT NULL,
    holder bigint NOT NULL DEFAULT 0,
    holder_org text COLLATE "C" NOT NULL DEFAULT '',
    held_until timestamptz NOT NULL DEFAULT '-infinity',
    PRIMARY KEY (org, slot)
) WITH (fillfactor = 70);
