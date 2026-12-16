-- loom.oauth_signin_state holds up to 2,000,000 keys (sizing: docs/operations/sso.md).
--
-- A KeeperMap's key limit is an engine argument, so the table is replaced. The
-- new table names the same Keeper path and keeps every key: dropping the old
-- table frees no key while another table names the path.
CREATE OR REPLACE TABLE loom.oauth_signin_state
(
    `claim_key` String,
    `value` String,
    `expires_at` UInt32
)
ENGINE = KeeperMap('/loom/oauth_signin_state', 2000000)
PRIMARY KEY claim_key;
