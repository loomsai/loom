-- Versioned control state on ClickHouse Keeper (server/core/control_state.py): one JSON value
-- per key, changed by compare-and-set. `key` names the feature that owns the value and its
-- subject (`<feature>:<subject>`); `body` is the feature's whole control state for the subject;
-- `rev` is the key's version, raised by one in the same strict statement that replaces `body`,
-- so it is the fence a reader waits on and never a clock; `gen` is the document's incarnation,
-- a random hex set at create and carried unchanged by every compare-and-set: a key deleted
-- and created again has a new `gen` at revision 1, so a conditional write or delete that read
-- an earlier incarnation cannot match the new one; `by` is a nonce of the write that made the
-- value, read back to tell a landed write from a lost one. Of two writers
-- that read one value one lands (`keeper_map_strict_mode = 1`: Keeper checks the znode version
-- in the same multi-op as the write, as it does for loom.task_leases and the keys of
-- loom._migration_lock).
--
-- A Keeper key per subject: a change is one Keeper write and no part. The table knows no
-- feature.
CREATE TABLE IF NOT EXISTS loom.control_state
(
    `key` String,
    `rev` UInt64 DEFAULT 1,
    `by` String DEFAULT '',
    `gen` String DEFAULT '',
    `body` String DEFAULT ''
)
ENGINE = KeeperMap('/loom/control_state')
PRIMARY KEY key;
