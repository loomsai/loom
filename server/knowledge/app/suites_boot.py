"""The copy of the regression suites a ClickHouse-only deployment left, run before a
process serves under the Postgres authority.

Under the Postgres authority the suites live in Postgres alone
(`server/knowledge/app/suite_stores.py`). A deployment that kept them in ClickHouse (an
upgrade from 1.4, or a move from the ClickHouse authority) holds them there, every row
with `id` ''. A boot that finds no marker in `loom.suites_backfill` copies them: a walk
over the namespaces holding such rows, in key order, each namespace a page of rows at a
time in a transaction holding its suite lock shared, so an erasure runs before or after
a page, never between its read and its insert. A copy keeps the row's derived id, so a
second copy inserts nothing. The walk records each namespace it finished, so a boot cut
short goes on from there, and processes booting together share it; the marker is set
once the walk has gone over every namespace. With the marker set no copy runs: no
process of a build that writes the suites to ClickHouse serves beside this one under
the Postgres authority, the first release after 1.4 being a full stop
(docs/architecture/rolling-upgrades.md, "The regression suites in Postgres").
"""

from __future__ import annotations

import logging
from typing import Any

from server.core import pg
from server.core.ch import query_tag
from server.knowledge.domain.suites import PG_TABLES
from server.knowledge.store import pg_suites, suite_copies

log = logging.getLogger("loom.knowledge.suites_boot")


async def copy_at_boot(ch: Any) -> int:
    """Under the Postgres authority, copy the suite rows a ClickHouse-only deployment
    left unless an earlier boot did; the rows copied."""
    if not pg.enabled():
        return 0
    with query_tag("boot.suites_copy"):
        # The boot's own session: no statement timeout, so a publish or an erasure that
        # holds a namespace's lock delays the copy and never fails the boot.
        async with pg.migration_session() as conn:
            walk = await pg_suites.open_walk(conn)
            if walk is None:
                return 0
            copied = await _walk(conn, walk, ch)
    if copied:
        log.info("copied %d regression suite rows a ClickHouse-only deployment left", copied)
    return copied


async def _walk(conn: Any, walk: pg_suites.Walk, ch: Any) -> int:
    """The walk from where it stopped; stops early once another process ended it."""
    copied = 0
    after = walk.after
    while names := await suite_copies.namespaces(after, ch=ch):
        for org, namespace in names:
            if pg.unstorable(org) or pg.unstorable(namespace):
                continue  # Postgres stores neither the name nor a suite row of it
            copied += await _copy_namespace(conn, org, namespace, ch)
            if not await pg_suites.advance_walk(conn, walk, org, namespace):
                return copied
        after = names[-1]
    await pg_suites.end_walk(conn, walk)
    return copied


async def _copy_namespace(conn: Any, org: str, namespace: str, ch: Any) -> int:
    """The namespace's rows a ClickHouse-only deployment wrote, copied a page at a time
    under its suite lock; how many were new."""
    copied = 0
    for table, spec in suite_copies.TABLES.items():
        after = None
        while True:
            async with conn.transaction():
                # Idle in the transaction while the ClickHouse read runs.
                idle_ms = pg.idle_across_ch_read_ms()
                await conn.execute(f"SET LOCAL idle_in_transaction_session_timeout = {idle_ms}")
                await pg.lock_suites(conn, org, [namespace], exclusive=False)
                rows = await suite_copies.page(table, org, namespace, after, ch=ch)
                copied += await pg_suites.copy(conn, PG_TABLES[table], org, namespace, rows)
            if len(rows) < spec.page_rows:
                break
            after = suite_copies.key_of(table, rows[-1])
    return copied
