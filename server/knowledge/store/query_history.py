"""Query-history registration rows; credentials stay sealed on this boundary."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from server.core import org_registry
from server.core.ch import sequential_reads
from server.core.repo_base import _CHClient, _default_client

TABLE = "loom.query_history_sources"
_COLUMNS = (
    "org, namespace, agent, user_id, session_id, name, source_id, host, port, secure, "
    "user, password_enc, cluster, databases, actor, source_class, created_at, "
    "tombstoned_at, version, query_log"
)


async def find(
    org: str, namespace: str, name: str, *, ch: _CHClient | None = None
) -> dict[str, Any] | None:
    with sequential_reads():
        return await (ch or _default_client()).query_one(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND name = {name:String} LIMIT 1",
            params={"org": org, "ns": namespace, "name": name},
        )


async def list_sources(
    org: str, namespace: str, limit: int, *, ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    with sequential_reads():
        return await (ch or _default_client()).query_all(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String} AND tombstoned_at IS NULL "
            "ORDER BY name LIMIT {lim:UInt32}",
            params={"org": org, "ns": namespace, "lim": limit},
        )


async def active_after(
    after: str, limit: int, *, refused: Sequence[str], ch: _CHClient | None = None
) -> list[dict[str, Any]]:
    """The live sources the drafting worker reads, in rotation order. A source
    registered for schema checks only (`query_log = 0`) is never one of them, and the
    `refused` orgs' sources wait without taking a slot."""
    params: dict[str, Any] = {"after": after, "lim": limit}
    left_out = org_registry.ch_refused_sql("org", refused, params)
    return await (ch or _default_client()).query_all(
        f"SELECT {_COLUMNS} FROM {TABLE} FINAL "
        "WHERE source_id > {after:UUID} "
        f"AND tombstoned_at IS NULL AND query_log = 1{left_out} "
        "ORDER BY source_id LIMIT {lim:UInt32}",
        params=params,
    )


async def sealed_keys(*, ch: _CHClient | None = None) -> list[dict[str, Any]]:
    """The key of every registration that holds a sealed password, for `loom secrets
    reseal`; a removed one holds none."""
    return await (ch or _default_client()).query_all(
        f"SELECT org, namespace, name FROM {TABLE} FINAL WHERE password_enc != '' "
        "ORDER BY org, namespace, name"
    )


async def insert(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    await (ch or _default_client()).insert(
        TABLE,
        [{column: row[column] for column in _COLUMNS.split(", ")}],
        settings={"async_insert": 0, "wait_for_async_insert": 1},
    )


async def next_source_version(org: str, namespace: str, name: str) -> int:
    from server.core.versions import next_version

    return await next_version(
        _default_client(), TABLE, {"org": org, "namespace": namespace, "name": name}
    )
