"""The retention a namespace and its org set: the keyed reads of the row stamps and the
org ops, and the write of an org's default.

Both tables lead their sort key with org, so each read selects by primary key. A key
list is bound in chunks that fit one form field (`server/core/ch_params.py`). Under the
Postgres authority both are Postgres tables (`server.core.pg_registry`,
`server.core.pg_org_retention`).
"""

from __future__ import annotations

from typing import Any

from server.core import governance_journal, pg, pg_org_retention, pg_registry
from server.core.ch_params import chunks
from server.core.repo_base import _CHClient, _default_client

# A read just after a change on another replica still sees it (SharedMergeTree, one
# server); `ops.doctor`'s replica_consistency line names the clusters where it may not.
_SEQUENTIAL = " SETTINGS select_sequential_consistency = 1"


async def namespace_days(
    keys: list[tuple[str, str]], *, ch: _CHClient | None = None
) -> dict[tuple[str, str], tuple[int, int]]:
    """(retention_days, warm_days) of each registered (org, namespace) among `keys`:
    the Postgres head's under the Postgres authority, which a stamp must not read behind."""
    out: dict[tuple[str, str], tuple[int, int]] = {}
    if pg.enabled():
        stored = [k for k in keys if not pg.unstorable(k)]  # the head holds no such name
        rows = await pg_registry.select(
            ("org", "namespace", "retention_days", "warm_days"),
            "(org, namespace) IN (SELECT * FROM unnest($1::text[], $2::text[]))",
            [k[0] for k in stored],
            [k[1] for k in stored],
        )
        return {
            (str(r["org"]), str(r["namespace"])): (r["retention_days"], r["warm_days"])
            for r in rows
        }
    ch = ch or _default_client()
    for chunk in chunks(keys):
        rows = await ch.query_all(
            "SELECT org, namespace, retention_days, warm_days FROM loom.namespaces FINAL"
            " WHERE (org, namespace) IN {keys:Array(Tuple(String, String))}" + _SEQUENTIAL,
            params={"keys": chunk},
        )
        for r in rows:
            out[(str(r["org"]), str(r["namespace"]))] = (
                int(r["retention_days"] or 0),
                int(r["warm_days"] or 0),
            )
    return out


async def org_days(orgs: list[str], *, ch: _CHClient | None = None) -> dict[str, int]:
    """The default retention_days of each of `orgs` that set one."""
    if pg.enabled():
        return await pg_org_retention.days(orgs)
    ch = ch or _default_client()
    out: dict[str, int] = {}
    for chunk in chunks(orgs):
        rows = await ch.query_all(
            "SELECT org, retention_days FROM loom.org_retention FINAL"
            " WHERE org IN {orgs:Array(String)}" + _SEQUENTIAL,
            params={"orgs": chunk},
        )
        out.update({str(r["org"]): int(r["retention_days"] or 0) for r in rows})
    return out


async def org_row(org: str, *, ch: _CHClient | None = None) -> dict[str, Any] | None:
    """The org's default retention row; None when it was never set."""
    if pg.enabled():
        return await pg_org_retention.row(org)
    ch = ch or _default_client()
    row: dict[str, Any] | None = await ch.query_one(
        "SELECT retention_days, retention_changed_at, retention_lowered_at,"
        " retention_lengthened_at, updated_by, updated_at"
        " FROM loom.org_retention FINAL WHERE org = {org:String} LIMIT 1" + _SEQUENTIAL,
        params={"org": org},
    )
    return row


async def insert_org_row(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    """Write the org's default, committed before it returns (the next read must see it).
    Under Postgres, text it cannot store is refused (422) before the journal reads or
    records anything."""
    if pg.enabled():
        pg_org_retention.refuse(row)

    async def write() -> None:
        if pg.enabled():
            await pg_org_retention.write(row)
            return
        client = ch or _default_client()
        await client.insert(
            "loom.org_retention", [row], settings={"async_insert": 0, "wait_for_async_insert": 1}
        )

    await governance_journal.governed_write("loom.org_retention", [row], write)
