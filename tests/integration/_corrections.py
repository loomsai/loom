"""The corrections a server-backed test seeds, reads or erases where the server keeps them:
under the Postgres authority the Postgres heads (`server/knowledge/store/pg_corrections.py`),
which no build writes to ClickHouse there, else the ClickHouse versions. The test's process
runs under the server's authority, as the CI jobs set it.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator, Sequence
from datetime import timedelta
from typing import Any

import pytest

from server.core import pg
from server.core.ch import get_client
from server.core.datetimes import naive_utc_now
from server.erasure.store import steps_ledgers, steps_pg
from server.knowledge.app import corrections as corrections_app
from server.knowledge.store import corrections as corrections_store
from server.knowledge.store import pg_corrections


def first_version(org: str, namespace: str, correction_id: str, **columns: Any) -> dict[str, Any]:
    """Version 1 of an open correction of a host no token of the tests names, last written
    now, with every column the table declares; `columns` sets columns by name."""
    now = naive_utc_now()
    row = {
        "org": org,
        "namespace": namespace,
        "agent": "cli",
        "user_id": "-",
        "session_id": "-",
        "correction_id": correction_id,
        "version": 1,
        "attempt": 1,
        "opened_by": "process:sa:host",
        "people": ["host"],
        "report_ids": [],
        "run_id": "",
        "inputs": "[]",
        "limits": "{}",
        "max_idle_s": 3600,
        "state": "open",
        "result": "",
        "reason": "",
        "stages": "[]",
        "cost_usd": 0.0,
        "plan": "",
        "plan_sha256": "",
        "plan_state": "",
        "plan_items": 0,
        "applied_items": 0,
        "outcomes": "[]",
        "decided_by": "",
        "decision_reason": "",
        "actor": "process:sa:host",
        "source_class": "asserted",
        "opened_at": now,
        "updated_at": now,
    }
    return {**row, **columns}


async def insert(*rows: dict[str, Any]) -> None:
    """Store `rows`, each a correction version with every column the table declares, as
    the record's writer stores it: under ClickHouse-only in one insert; under Postgres in
    one transaction, each as the head of a correction that has none, else over the head
    at the version below it. A version the store does not take fails the test."""
    if not rows:
        return
    if not pg.enabled():
        await get_client().insert(
            corrections_store.TABLE,
            [{c: row[c] for c in corrections_store.COLUMNS} for row in rows],
            settings={"async_insert": 0, "wait_for_async_insert": 1},
        )
        return
    async with pg.transaction() as conn:
        for row in rows:
            if await pg_corrections.insert_new(conn, row) is None:
                below = int(row["version"]) - 1
                updated = await pg_corrections.update_at_version(conn, row, below)
                assert updated, row


async def stored(org: str, namespace: str) -> list[dict[str, Any]]:
    """The namespace's stored corrections, by id: under Postgres each correction's head;
    under ClickHouse-only every version a merge has not folded yet, oldest first, so the
    last of an id is its head."""
    if pg.enabled():
        rows = await pg.fetch(
            f"SELECT {', '.join(pg_corrections.COLUMNS)} FROM {pg_corrections.TABLE}"
            " WHERE org = $1 AND namespace = $2 ORDER BY correction_id",
            org,
            namespace,
        )
        return [pg_corrections.HEADS.out(r) for r in rows]
    rows = await get_client().query_all(
        "SELECT * FROM loom.corrections WHERE org = {org:String} AND namespace = {ns:String}"
        " ORDER BY correction_id, version SETTINGS select_sequential_consistency = 1",
        params={"org": org, "ns": namespace},
    )
    return [dict(r) for r in rows]


async def heads(org: str, namespace: str) -> dict[str, dict[str, Any]]:
    """The newest stored version of each of the namespace's corrections. A ClickHouse merge
    may already have folded the versions below it, so a test counts no versions."""
    return {r["correction_id"]: r for r in await stored(org, namespace)}


async def changed(
    org: str, namespace: str, ids: Sequence[str], *, idle_s: int = 0, **columns: Any
) -> None:
    """The next version of each stored correction in `ids`, as the record's writer writes
    a change: the whole head with `columns` set, last written `idle_s` seconds ago."""
    held = await heads(org, namespace)
    at = naive_utc_now() - timedelta(seconds=idle_s)
    await insert(
        *(
            {**held[i], "version": int(held[i]["version"]) + 1, "updated_at": at, **columns}
            for i in ids
        )
    )


async def erase_user(org: str, spellings: Sequence[str]) -> int:
    """The corrections' user erasure step of the store that holds them; `spellings`
    lower-cased."""
    if pg.enabled():
        return await steps_pg.delete_pg_corrections_by_user(org, spellings)
    return await steps_ledgers.delete_corrections_by_user(org, spellings)


async def erase_namespace(org: str, namespace: str) -> int:
    """The corrections' namespace erasure step of the store that holds them."""
    if pg.enabled():
        return await steps_pg.delete_pg_corrections_by_namespace(org, namespace)
    return await steps_ledgers.delete_corrections_by_namespace(org, namespace)


@contextlib.contextmanager
def replies_lost() -> Iterator[None]:
    """Inside it each correction write lands, then raises ConnectionError, as a reply
    lost once the store took the write: ClickHouse-only's insert inside the write fence,
    the Postgres authority's commit."""
    target, name = (
        (corrections_app, "write_version")
        if pg.enabled()
        else (corrections_store, "insert_version")
    )
    write = getattr(target, name)

    async def lands_then_fails(*args: Any, **kw: Any) -> Any:
        await write(*args, **kw)
        raise ConnectionError("the reply was lost")

    with pytest.MonkeyPatch.context() as patched:
        patched.setattr(target, name, lands_then_fails)
        yield
