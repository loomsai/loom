"""The name-in-use lookup reads one tenant's rows of the state tables, however many other
tenants' rows they hold.

`loom.sso_links`, `loom.sql_access` and `loom.erasure_requests` are not sorted by the
name. Their branches list the name's keys from a projection sorted by it (migration
187), then read those keys through the table's own key. The test copies the state
tables into a private database, gives one org rows of other names, runs the lookup for
a fresh name, then adds 2,000 other orgs' rows and runs it again: the rows it reads
grow by no more than the boundary granules of the ranges it reads.
"""

from __future__ import annotations

import asyncio
import secrets
from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.core.ch import query_tag
from server.core.schema import status as schema_status
from server.identity.store import namespace_census
from tests.integration._resources import unique_org

ORG = unique_org("name-in-use")
FRESH = "fresh"
GRANULE = 8192  # index_granularity of the three tables and of their projections
# Ranges each lookup reads per part: sso_links and sql_access read one (org, namespace)
# range of their projection and an empty key set of the table; erasure_requests reads
# the (org, 'namespace', name), (org, 'namespace_list') and (org, 'session') ranges of its
# projection and an empty key set. An empty range reads at most one granule of other rows,
# a range holding rows (the org's session range holds its session rows) at most two.
RANGES = {"sso_links": 2, "sql_access": 2, "erasure_requests": 6}
PROJECTIONS = {
    "sso_links": "by_namespace",
    "sql_access": "by_namespace",
    "erasure_requests": "by_scope",
}

# The test org's rows name other namespaces, so the fresh name's ranges hold none of
# them but its namespace_list and session ranges, which name only other namespaces.
_ORG_ROWS = [
    "INSERT INTO {db}.sso_links (email, org, namespace, linked, version)"
    " SELECT concat('p', toString(number), '@acme.test'), {org:String},"
    " concat('n', toString(number)), 1, 1 FROM numbers(100)",
    "INSERT INTO {db}.sql_access (user_name, org, namespace, granted)"
    " SELECT concat('bi', toString(number)), {org:String}, concat('n', toString(number)), true"
    " FROM numbers(100)",
    "INSERT INTO {db}.erasure_requests (id, org, scope_type, scope_value, status, version)"
    " SELECT generateUUIDv4(), {org:String}, if(number % 2 = 0, 'namespace', 'namespace_list'),"
    " if(number % 2 = 0, concat('n', toString(number)), concat('[\"n', toString(number), '\"]')),"
    " 'queued', 1 FROM numbers(100)",
    "INSERT INTO {db}.erasure_requests (id, org, scope_type, scope_value, status, version)"
    " SELECT generateUUIDv4(), {org:String}, 'session', concat('{\"namespace\": \"n',"
    " toString(number), '\", \"session_id\": \"s', toString(number), '\"}'), 'queued', 1"
    " FROM numbers(100)",
]
_OTHER_ORGS = [
    "INSERT INTO {db}.sso_links (email, org, namespace, linked, version)"
    " SELECT concat('u', toString(number), '@x.test'), concat('o', toString(number % 2000)),"
    " if(number % 7 = 0, {ns:String}, concat('n', toString(number))), 1, 1"
    " FROM numbers(200000)",
    "INSERT INTO {db}.sql_access (user_name, org, namespace, granted)"
    " SELECT concat('u', toString(number)), concat('o', toString(number % 2000)),"
    " if(number % 7 = 0, {ns:String}, concat('n', toString(number))), true"
    " FROM numbers(200000)",
    "INSERT INTO {db}.erasure_requests (id, org, scope_type, scope_value, status, version)"
    " SELECT generateUUIDv4(), concat('o', toString(number % 2000)),"
    " if(number % 2 = 0, 'namespace', 'namespace_list'),"
    " if(number % 2 = 0, {ns:String}, concat('[\"', {ns:String}, '\"]')), 'queued', 1"
    " FROM numbers(50000)",
    "INSERT INTO {db}.erasure_requests (id, org, scope_type, scope_value, status, version)"
    " SELECT generateUUIDv4(), concat('o', toString(number % 2000)), 'session',"
    ' concat(\'{"namespace": "\', {ns:String}, \'", "session_id": "s\','
    " toString(number), '\"}'), 'queued', 1 FROM numbers(50000)",
]


@pytest.fixture
async def ch() -> AsyncIterator[Any]:
    from server.core.ch import get_client

    c = get_client()
    await c.connect()
    yield c
    await c.disconnect()


@pytest.fixture
async def db(ch: Any) -> AsyncIterator[str]:
    """A private database holding every state table, as the schema defines it."""
    name = f"it_name_in_use_{secrets.token_hex(4)}"
    await ch.execute(f"CREATE DATABASE {name}")
    try:
        for table in namespace_census.STATE_TABLES:
            short = table.removeprefix("loom.")
            await ch.execute(f"CREATE TABLE {name}.{short} AS {table}")
        yield name
    finally:
        await ch.execute(f"DROP DATABASE IF EXISTS {name} SYNC")


class _Scratch:
    """The lookup's client, with its tables read from the private database."""

    def __init__(self, ch: Any, db: str) -> None:
        self.ch = ch
        self.db = db

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> Any:
        return await self.ch.query_one(sql.replace("loom.", f"{self.db}."), params)


async def _fill(ch: Any, db: str, statements: list[str]) -> None:
    for statement in statements:
        await ch.execute(statement.replace("{db}", db), params={"org": ORG, "ns": FRESH})
    for table in RANGES:
        await ch.execute(f"OPTIMIZE TABLE {db}.{table} FINAL")


async def _read_rows(ch: Any, db: str) -> tuple[int, list[str]]:
    """The rows one lookup of the fresh name reads, and the projections it reads."""
    tag = f"name-in-use-{secrets.token_hex(4)}"
    # The guard reads the ledger again inside the lookup: the client's own read, no row of this tag.
    schema_status.reset_cache()
    with query_tag(tag):
        assert not await namespace_census.in_use(ORG, FRESH, [], ch=_Scratch(ch, db))
    for _ in range(50):
        await ch.execute("SYSTEM FLUSH LOGS query_log")
        rows = await ch.query_all(
            "SELECT read_rows, projections FROM system.query_log"
            " WHERE type = 'QueryFinish' AND event_date >= yesterday()"
            " AND (log_comment = {tag:String} OR startsWith(log_comment, {tag_sp:String}))",
            params={"tag": tag, "tag_sp": f"{tag} "},
        )
        if rows:
            assert len(rows) == 1, rows
            return int(rows[0]["read_rows"]), [str(p) for p in rows[0]["projections"]]
        await asyncio.sleep(0.1)
    raise AssertionError("the lookup is not in system.query_log")


async def test_a_lookup_reads_no_more_of_other_tenants_rows_than_its_boundary_granules(
    ch: Any, db: str
) -> None:
    # Fails when a branch reads the whole table: on a table sorted by email, user or id,
    # every one of the other orgs' 500,000 rows.
    await _fill(ch, db, _ORG_ROWS)
    before, _ = await _read_rows(ch, db)
    await _fill(ch, db, _OTHER_ORGS)
    after, projections = await _read_rows(ch, db)
    bound = 0
    for table, ranges in RANGES.items():
        parts = await ch.query_one(
            "SELECT count() AS n FROM system.parts"
            " WHERE database = {db:String} AND table = {table:String} AND active",
            params={"db": db, "table": table},
        )
        bound += ranges * int(parts["n"]) * GRANULE
    assert after - before <= bound, (before, after, bound)
    read = {f"{db}.{t}.{p}" for t, p in PROJECTIONS.items()}
    assert read <= set(projections), projections
