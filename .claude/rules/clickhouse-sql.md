---
paths:
  - "server/**/store/**"
  - "server/core/ch.py"
  - "server/core/ch_writes.py"
  - "server/core/pg.py"
  - "server/cli/authority_mover.py"
  - "server/cli/cell_*_pg.py"
  - "server/cli/cell_restore.py"
  - "server/core/schema/**"
  - "server/observability/**"
  - "schemas/**"
  - "scripts/ops/**"
---

# ClickHouse and Postgres statements

- Bind values as server-side parameters (`{org:String}`, `params={...}`); never format a caller's value into SQL.
- Every statement goes through `server/core/ch.py`. It marks naive datetimes UTC on insert; a raw `clickhouse_connect` client reads them as the host's local time and shifts every row. A loop outside a transport, the worker supervisor or the CLI calls `set_query_tag(...)` so `system.query_log.log_comment` names it.
- A ledger row that shares its insert with other rows is built with `encodable_row` (`server/core/ch_writes.py`), which stores `?` in place of what UTF-8 cannot encode.
- Hot paths filter on a prefix of the table's `ORDER BY` key, carry a `LIMIT`, and use `FINAL` only on `ReplacingMergeTree` reads that need the latest version.
- `SELECT * REPLACE (expr AS col) … WHERE col = …` filters on `expr`, not on the stored `col`: the alias shadows the column. Filter in an inner query, and check `written_rows` of an `INSERT … SELECT` before trusting it.
- A `DELETE` or mutation on the target of a refreshable materialized view that is not `APPEND` never finishes (each refresh exchanges the table); a `DELETE` on a `TO` view goes to its target table.
- `DateTime` ends in 2106. A "never" expiry cast through `toDateTime` wraps into the past and a `TTL` on it drops the row at once; use `DateTime64` or a sentinel the `TTL` expression excludes.
- A new `ALTER … UPDATE|DELETE` is a mutation: add it to `_EXPECTED_MUTATIONS` with its reason (`tests/unit/test_clickhouse_mutation_inventory.py`). Prefer a new version row, a tombstone column or a lightweight `DELETE FROM`; a table that carries a projection takes `ALTER TABLE … DELETE` instead (the same test). Never make a request wait on a mutation.
- A ClickHouse lightweight `UPDATE … SET` is listed in `_EXPECTED_LIGHTWEIGHT_UPDATES` with its reason (the same test); none goes on a governance or sync path: write a version row or a tombstone.
- No statement turns the query cache or the query condition cache on (`tests/unit/test_clickhouse_statement_lint.py`). A statement whose answer decides access, erasure or existence (a grant or revocation load, a permission check, a retirement listing, a residue count, an idempotency replay) runs inside `ch.decision_reads()` or sends `ch.decision_settings()`, which turn the condition cache off; add its funnel to `tests/unit/test_ch_decision_settings.py`.
- Measure a query change on real data with `system.query_log` (`read_rows`, `read_bytes`, `memory_usage`, `query_duration_ms`), not wall clock alone.
- Every Postgres connection `server/core/pg.py` hands out is pooled, except those of `pg.dedicated`, `pg.connect_dedicated`, `pg.lock_session` (a source write's lock session, reused only after `pg_advisory_unlock_all`) and `pg.listen_session` (the cache generations' `LISTEN`, `server/core/pg_listen.py`). A statement on a pooled one leaves no session state, since the pool's release resets nothing beyond rolling back an open transaction (`docs/architecture/storage-authority.md`). A session `SET`, `set_config(..., false)`, a session advisory lock, a `WITH HOLD` cursor, a temporary table without `ON COMMIT DROP` or an SQL `PREPARE` runs on `pg.dedicated`. `pg.lock_session` is the source lock's alone: the next source write inherits the session state a hold left on it. `tests/unit/test_pg_pooled_session_state.py` does not see a `SET` built elsewhere and passed by name.
