"""Statements on a registered ClickHouse target, read raw and parsed on the event loop.

clickhouse-connect's own query path parses the native format in the loop's default
executor, so a slow target would hold the threads Loom's own ClickHouse reads need. Every
statement here goes through `raw_query`, whose body comes uncompressed, and each line is
parsed on the loop. A client's own start-up statements are its only native reads, once,
under the connection bound.
"""

from __future__ import annotations

import asyncio
import json
import math
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from typing import Any, Final

from server.core.remote_ch import connect
from server.live.domain.checks import COMMENT_CHARS

CREDENTIAL_PURPOSE: Final = "live_sources.credential"
# The bound of a connection and of each check statement.
# not a setting: a protocol bound, alike on every deployment
_CONNECT_TIMEOUT_S: Final = 10.0

# ---- the statements of items 4 to 11 on the login's connection, each one bounded read

# The user's own mode: `readonly` 1 or 2, and no DDL.
MODE_SQL: Final = "SELECT getSetting('readonly') AS readonly, getSetting('allow_ddl') AS allow_ddl"
# Each named setting's value for the user, and `readonly` 1 when the user cannot change it.
SETTINGS_SQL: Final = (
    "SELECT name, value, readonly, min, max FROM system.settings "
    "WHERE name IN {names:Array(String)}"
)
# The direct grants name the roles, FINAL adds what they grant, and the enabled roles carry
# the admin options of the whole chain.
GRANTS_SQL: Final = ("SHOW GRANTS", "SHOW GRANTS FINAL")
ENABLED_ROLES_SQL: Final = "SELECT role_name, with_admin_option FROM system.enabled_roles"
# The plan, not a count: a count of other users' rows is 0 whenever nobody else runs one.
PROCESSES_PLAN_SQL: Final = "EXPLAIN SELECT count() FROM system.processes"
QUOTA_SQL: Final = (
    "SELECT quota_name, max_queries, max_query_selects, max_read_rows, max_read_bytes, "
    "max_execution_time FROM system.quota_usage LIMIT 100"
)
# Whether the user has a settings profile enabled, inherited ones included
# (`currentProfiles()` leaves those out).
PROFILE_SQL: Final = "SELECT has(enabledProfiles(), {name:String}) AS held"
# One allowed object, its two names bound as identifiers.
OBJECT_SQL: Final = "SELECT * FROM {db:Identifier}.{t:Identifier} LIMIT 0"
# not a setting: the columns one checklist describes, at most
COLUMNS_READ_MAX: Final = 20_000
# Each comment is cut by the server, so a target's long comments never reach Loom.
_COMMENT: Final = f"substringUTF8(comment, 1, {COMMENT_CHARS}) AS comment"
COLUMNS_SQL: Final = (
    f"SELECT database, table, name, type, {_COMMENT}, is_in_primary_key, is_in_sorting_key "
    "FROM system.columns "
    "WHERE database IN {dbs:Array(String)} "
    "AND concat(database, '.', table) IN {objects:Array(String)} "
    f"ORDER BY database, table, position LIMIT {COLUMNS_READ_MAX}"
)
TABLES_SQL: Final = (
    f"SELECT database, name, engine, {_COMMENT}, sorting_key, primary_key, partition_key, "
    "total_rows "
    "FROM system.tables "
    "WHERE database IN {dbs:Array(String)} "
    "AND concat(database, '.', name) IN {objects:Array(String)} "
    # as many as a registration's objects
    "LIMIT 256"
)


async def client(
    target: Mapping[str, Any],
    *,
    password: str,
    address: str,
    read_timeout_s: float = _CONNECT_TIMEOUT_S,
    query_settings: Mapping[str, Any] | None = None,
) -> Any:
    """A client of `target` (its `host`, `port`, `secure`, `database` and `login`) pinned
    to the vetted `address`, sending no `readonly` of its own: a user the target holds at
    `readonly = 1` refuses a statement that sets it. Built within the connection bound;
    `read_timeout_s` bounds each wait for the target's next bytes."""
    return await asyncio.wait_for(
        connect(
            target["host"],
            address=address,
            port=target["port"],
            secure=target["secure"],
            database=target["database"],
            user=target["login"],
            password=password,
            client_name="loom-live",
            send_receive_timeout=math.ceil(read_timeout_s),
            query_settings=dict(query_settings or {}),
            readonly=None,
        ),
        timeout=_CONNECT_TIMEOUT_S,
    )


@asynccontextmanager
async def connection(
    target: Mapping[str, Any],
    *,
    password: str,
    address: str,
    query_settings: Mapping[str, Any] | None = None,
) -> AsyncIterator[Any]:
    """A `client` of `target`, closed on exit."""
    held = await client(target, password=password, address=address, query_settings=query_settings)
    try:
        yield held
    finally:
        await held.close()


async def _raw(
    client: Any,
    sql: str,
    params: Mapping[str, Any] | None,
    fmt: str,
    settings: Mapping[str, Any] | None,
    headers: Mapping[str, str] | None = None,
) -> list[Any]:
    body = await asyncio.wait_for(
        client.raw_query(
            sql,
            parameters=dict(params or {}),
            settings=dict(settings or {}),
            fmt=fmt,
            transport_settings=dict(headers or {}),
        ),
        timeout=_CONNECT_TIMEOUT_S,
    )
    return [json.loads(line) for line in bytes(body).splitlines() if line.strip()]


async def query(
    client: Any,
    sql: str,
    params: Mapping[str, Any] | None = None,
    *,
    settings: Mapping[str, Any] | None = None,
    headers: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    """The rows of one bounded statement, each as a dict. `headers` go with the request
    (a trace context)."""
    return await _raw(client, sql, params, "JSONEachRow", settings, headers)


async def columns(
    client: Any,
    sql: str,
    params: Mapping[str, Any] | None = None,
    *,
    settings: Mapping[str, Any] | None = None,
) -> list[tuple[str, str]]:
    """The (name, type) pairs of the columns a statement answers: its first two lines."""
    names, types, *_ = await _raw(
        client, sql, params, "JSONCompactEachRowWithNamesAndTypes", settings
    )
    return list(zip(names, types, strict=True))
