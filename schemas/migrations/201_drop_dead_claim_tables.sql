-- Four tables nothing reads or writes. Task claims live in loom.task_leases, grant and
-- account claims are keys of loom._migration_lock, OAuth exchanges are keys of
-- loom.oauth_signin_state, and the migrator's lock is loom._migration_lock. A server that
-- had no Keeper when 028 and 029 ran never created the two KeeperMap tables.
DROP TABLE IF EXISTS loom.task_claims;

DROP TABLE IF EXISTS loom.oauth_claims;

DROP TABLE IF EXISTS loom.grant_claims;

DROP TABLE IF EXISTS loom._migration_lease;
