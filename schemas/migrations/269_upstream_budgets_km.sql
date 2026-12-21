-- The upstream budgets under the ClickHouse authority: one KeeperMap key per (org,
-- credential, upstream, method class), the state every process draws from
-- (server/core/upstream_budget.py, docs/architecture/upstream-budgets.md). A write is an
-- ALTER UPDATE under keeper_map_strict_mode = 1 that raises unless the key still holds the
-- fencing token it read, so it answers whether it landed. Ids, rates and times: no memory
-- content. Under the Postgres authority the budgets are rows of Postgres
-- loom.upstream_budgets, and no statement reaches this table.
CREATE TABLE IF NOT EXISTS loom.upstream_budgets_km
(
    `budget_key` String,            -- sha256 hex of the JSON array [org, credential_id, upstream, method_class]
    `org` String,
    `credential_id` String,
    `upstream` String,
    `method_class` String,
    `fencing_token` UInt64,
    `state` String,                 -- the budget's state as JSON, the Postgres columns' names and times
    `updated_at` DateTime64(3)
)
ENGINE = KeeperMap('/loom/upstream_budgets')
PRIMARY KEY budget_key;
