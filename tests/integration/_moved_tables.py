"""The Postgres-mode check on the tables a release moves to Postgres: once the one-time step
`table_copied:<table>` of `boot.MODE_STEPS` has passed (its row in `loom.mode_step_passes`,
`server/core/mode_steps.py`), no server statement reads or writes the ClickHouse table
<table> but the step's own, org deletion's, a user erasure's delete of the rows the copy
left where the table has one (`steps_principals.ALIASES_TAG`), and the erasure reclaim
pass's `APPLY DELETED MASK`, which drops rows a delete already masked (such as the step's
own) and changes no row a read sees (`server/erasure/workers/reclaim.py`). It reads system.query_log at the end of each
run of the suite (`conftest._moved_tables_left_alone`), so it covers every path the run
drove; tests/unit/test_moved_auth_tables.py covers the sites a census can see.

A server statement carries a `log_comment` (its query tag, or the calling function:
`server.core.ch.query_settings`); a statement the suite sends on its own client carries
none, so seeding a table the server no longer reads is not counted.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

_COPIED = "table_copied:"

# Reads and writes: a backup, a restore or a schema check names the table too.
_STATEMENTS = """
SELECT splitByChar(' ', log_comment)[1] AS tag, query_kind, count() AS n, any(query) AS example
FROM system.query_log
WHERE type != 'QueryStart' AND has(tables, {table:String})
  AND event_time_microseconds >= fromUnixTimestamp64Micro({done_us:Int64})
  AND query_kind IN ('Select', 'Insert', 'Delete', 'Update', 'Alter')
  AND log_comment != '' AND tag NOT IN {exempt:Array(String)}
  AND NOT (tag = {mask_tag:String} AND positionCaseInsensitive(query, 'APPLY DELETED MASK') > 0)
GROUP BY tag, query_kind
ORDER BY tag, query_kind
"""


async def copies_done(dsn: str) -> dict[str, datetime]:
    """Each copying step the deployment's Postgres records as passed, and when."""
    import asyncpg

    conn = await asyncpg.connect(dsn)
    try:
        if not await conn.fetchval("SELECT to_regclass('loom.mode_step_passes') IS NOT NULL"):
            return {}
        rows = await conn.fetch(
            "SELECT step, passed_at FROM loom.mode_step_passes "
            "WHERE passed_at IS NOT NULL AND starts_with(step, $1)",
            _COPIED,
        )
    finally:
        await conn.close()
    return {r["step"]: r["passed_at"] for r in rows}


def statements_after_copy(client: Any, database: str, done: dict[str, datetime]) -> list[str]:
    """The server statements on the ClickHouse table of each passed copying step since it
    passed, but the step's, org deletion's, a user erasure's delete of what the copy left and
    the reclaim pass's mask; a table ClickHouse does not hold is named too, so a misnamed step
    cannot pass."""
    from server import boot
    from server.erasure.app import org_delete
    from server.erasure.store import steps_principals
    from server.erasure.workers import reclaim

    # The tag of a user erasure's step that deletes the rows a copy left, by copying step.
    erased = {"table_copied:person_aliases": steps_principals.ALIASES_TAG}
    client.command("SYSTEM FLUSH LOGS query_log")
    found = []
    for step in boot.MODE_STEPS:
        if step not in done:
            continue
        table = f"{database}.{step.removeprefix(_COPIED)}"
        if client.query(f"EXISTS TABLE {table}").result_rows != [(1,)]:
            found.append(f"{table}: step {step!r} copies a table ClickHouse does not hold")
            continue
        done_us = int(done[step].timestamp() * 1_000_000)
        exempt = [f"boot.{step}", f"worker.{org_delete.WORKER}"]
        exempt += [erased[step]] if step in erased else []
        mask_tag = f"worker.{reclaim.WORKER}"
        params = {"table": table, "done_us": done_us, "exempt": exempt, "mask_tag": mask_tag}
        for r in client.query(_STATEMENTS, parameters=params).named_results():
            found.append(
                f"{table}: {r['n']} {r['query_kind']} under {r['tag']!r}, e.g. {r['example'][:300]}"
            )
    return found
