"""The knowledge reports a server-backed test reads or seeds where the server keeps them:
under the Postgres authority the Postgres heads (`server/knowledge/store/pg_reports.py`),
which no build writes to ClickHouse there, else the latest ClickHouse versions. The test's
process runs under the server's authority, as the CI jobs set it.
"""

from __future__ import annotations

from typing import Any

from server.core import pg
from tests.integration import _in_process


async def held(
    ch_client: Any, org: str, columns: str, namespace: str = ""
) -> list[tuple[Any, ...]]:
    """`columns`, a select list, of each report of `org` (of `namespace` when given),
    sorted. Under Postgres it closes this loop's pool after the read (call it with no
    connection held), so a later `_in_process.run` in the process can close its own."""
    if pg.enabled():
        where, args = "org = $1", [org]
        if namespace:
            where, args = "org = $1 AND namespace = $2", [org, namespace]
        sql = f"SELECT {columns} FROM loom.knowledge_reports WHERE {where}"
        try:
            rows = [tuple(r) for r in await pg.fetch(sql, *args)]
        finally:
            await pg.close_pool()
    else:
        where = "org = {org:String}" + (" AND namespace = {ns:String}" if namespace else "")
        rows = ch_client.query(
            f"SELECT {columns} FROM loom.knowledge_reports FINAL WHERE {where}",
            parameters={"org": org, "ns": namespace},
        ).result_rows
    return sorted(tuple(r) for r in rows)


async def insert(ch_client: Any, *rows: dict[str, Any]) -> None:
    """`rows`, each a report's first version with the columns it names set and every other
    at its empty value, stored as the server's store holds them; every row names the
    columns the first names. With no rows it stores nothing. Under Postgres it closes this
    loop's pool after the write, as `held` does."""
    from server.knowledge.app.reports import blank_version
    from server.knowledge.store import pg_reports

    if not rows:
        return
    if not pg.enabled():
        columns = list(rows[0])
        values = [[row[c] for c in columns] for row in rows]
        ch_client.insert("loom.knowledge_reports", values, column_names=columns)
        return
    try:
        async with pg.transaction() as conn:
            for row in rows:
                full = {
                    **blank_version(row["org"], row["namespace"], row["reporter"]),
                    "actor": "",
                    "source_class": "asserted",
                    "updated_at": row["created_at"],
                    **row,
                }
                assert await pg_reports.insert_new(conn, full) is not None
    finally:
        await pg.close_pool()


def seed(ch_client: Any, *rows: dict[str, Any]) -> None:
    """`insert` for a test that is not async, on a loop of its own."""
    _in_process.run(lambda: insert(ch_client, *rows))
