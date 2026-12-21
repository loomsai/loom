"""The one write of `loom.namespaces` rows, under either authority.

Every op, route, worker and command that writes a namespace's directory row calls `write`,
so the row's access settings are journalled by their effect
(`governance_journal.governed_write`) whichever of them changes it. It lives here, beside
`authz.identity_write`, so the identity, tracker and code planes, the sign-up paths and
the CLI share it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Any

from server.auth.authz import identity_write
from server.core import governance_journal, pg, pg_registry
from server.core.ch import get_client

TABLE = "loom.namespaces"


async def write(
    org: str,
    rows: Sequence[Mapping[str, Any]],
    *,
    edit: pg_registry.Change | None = None,
    grants: bool = False,
    keep_date: bool = False,
    autoregister: bool = False,
    ch: Any = None,
    settings: Mapping[str, Any] | None = None,
    beside: Callable[[Any], Awaitable[None]] | None = None,
) -> list[dict[str, Any]]:
    """Write `org`'s namespace rows `rows`, each whole, as the write commits them, and
    return the rows written.

    Under the Postgres authority `edit` (when given) rewrites each one's head row under
    its lock instead (`pg_registry.change_all`: the row it returns for the row read, or
    for None when there is none), journalled in that transaction against the locked rows,
    and `grants` moves the org's grant maps with them. `keep_date` marks an erasure's
    rewrite through `edit`: the head versions it a second above the row it replaces, never
    by the clock (`pg_registry.put`); ClickHouse stores the row's own `updated_at`.
    `autoregister` rows land only below any explicit row (`pg_registry.autoregister`; in
    ClickHouse by their version), so only those of a name with no row are journalled.
    Under ClickHouse `rows` are inserted under the org's identity write, with the insert
    `settings`."""

    whole = [dict(r) for r in rows]
    if pg.enabled() and edit is not None:
        namespaces = [str(r["namespace"]) for r in whole]
        return await pg_registry.change_all(
            org, namespaces, edit, grants=grants, journal=_journalled, keep_date=keep_date
        )
    if pg.enabled():
        # Before governed_write records a narrowing that never commits.
        pg_registry.refuse(whole)

    async def run() -> None:
        if not pg.enabled():
            with identity_write(org):
                client = ch or get_client()
                if settings:
                    await client.insert(TABLE, whole, settings=dict(settings))
                else:
                    await client.insert(TABLE, whole)
        elif autoregister:
            await pg_registry.autoregister(whole)
        else:
            await pg_registry.write(whole, grants=grants, beside=beside)

    await governance_journal.governed_write(TABLE, whole, run, below_stored=autoregister)
    return whole


async def _journalled(
    held: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    write: Callable[[], Awaitable[pg_registry.Owed]],
    conn: Any,
) -> pg_registry.Owed:
    """An edit's write, journalled in its transaction: what commits is what the edit made
    of the head rows read under their locks, compared with those rows."""
    return await governance_journal.governed_write(TABLE, rows, write, stored=held, pg_conn=conn)
