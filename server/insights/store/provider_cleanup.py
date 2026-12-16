"""Remove journaled rebuild copies only after every live replacement is installed.

Caller holds a live exclusive fence, with readers, writers and deferred work
drained, on one pinned ClickHouse node. Local process inspection supplements that
barrier; it is not a substitute for a distributed acknowledgement.
"""

import asyncio
import time
from collections.abc import Callable
from uuid import UUID

from server.core.ch_names import PROVIDER_COPY_NAME, PROVIDER_COPY_PREFIX, SCHEMA, physical
from server.core.repo_base import _CHClient, _default_client
from server.insights.domain.provider_rebuild import REBUILD_TABLES
from server.insights.domain.provider_rebuild_manifest import RebuildManifest
from server.insights.store.provider_lock import ConfigurationLockUnavailable
from server.insights.store.provider_staging import StagingNames, _identifier


def _identities(manifest: RebuildManifest) -> tuple[dict[str, UUID], dict[str, UUID]]:
    manifest.require_prepared()
    live = {}
    copies = {}
    for table in manifest.tables:
        names = StagingNames(manifest.job_id, table.table)
        assert table.prepared_uuid is not None  # require_prepared establishes this for every row.
        live[table.table] = table.prepared_uuid
        copies[names.snapshot] = table.snapshot_uuid
        copies[names.target] = table.target_uuid
        copies[names.backup] = table.source_uuid
    return live, copies


async def _inspect(manifest: RebuildManifest, database: str, client: _CHClient) -> dict[str, UUID]:
    live, copies = _identities(manifest)
    rows = await client.query_all(
        "SELECT name, uuid FROM system.tables WHERE database = {database:String} "
        "AND (name IN {live:Array(String)} OR startsWith(name, {prefix:String}))",
        {
            "database": database,
            "live": list(live),
            "prefix": f"{PROVIDER_COPY_PREFIX}{manifest.job_id.hex}_",
        },
    )
    present = {str(row["name"]): UUID(str(row["uuid"])) for row in rows}
    if len(present) != len(rows) or any(
        present.get(name) != identity for name, identity in live.items()
    ):
        raise ValueError("Cleanup requires all published live table identities")
    private = {name: identity for name, identity in present.items() if name not in live}
    if any(copies.get(name) != identity for name, identity in private.items()):
        raise ValueError("Cleanup found an unjournaled or replaced rebuild copy")
    return private


# Unrelated queries that name a rebuild table (status polls, stats refreshes)
# finish in seconds; wait them out instead of failing the whole job.
IDLE_WAIT_S = 30.0
_IDLE_POLL_S = 0.5


async def _running(tables: list[str], database: str, client: _CHClient) -> int:
    queries = await client.query_one(
        "SELECT count() AS running FROM system.processes WHERE query_id != currentQueryID() "
        "AND arrayExists(name -> match(query, concat('(^|[^A-Za-z0-9_])', name, "
        "'([^A-Za-z0-9_]|$)')), {tables:Array(String)})",
        {"tables": tables},
    )
    mutations = await client.query_one(
        "SELECT count() AS running FROM system.mutations WHERE database = {database:String} "
        "AND table IN {tables:Array(String)} AND NOT is_done",
        {"database": database, "tables": tables},
    )
    total = 0
    for result in (queries, mutations):
        if result is None or type(result.get("running")) is not int or result["running"] < 0:
            raise ValueError("Rebuild cleanup work is running or its status is unknown")
        total += result["running"]
    return total


async def _assert_idle(tables: list[str], database: str, client: _CHClient) -> None:
    deadline = time.monotonic() + IDLE_WAIT_S
    while await _running(tables, database, client):
        if time.monotonic() >= deadline:
            raise ValueError("Rebuild cleanup work is running or its status is unknown")
        await asyncio.sleep(_IDLE_POLL_S)


async def cleanup_rebuild_copies(
    manifest: RebuildManifest,
    *,
    database: str = SCHEMA,
    ch: _CHClient | None = None,
) -> int:
    """Resume cleanup by UUID; never delete live tables or infer ownership by name.

    Missing private copies are an idempotent success. Any unexpected identity
    fails the whole preflight before the first DROP. Keep the fence and admission
    closed through the final census. This does not activate a provider.
    """
    database = physical(database)
    db = _identifier(database)
    client = ch or _default_client()
    private = await _inspect(manifest, database, client)
    live, copies = _identities(manifest)
    await _assert_idle([*live, *copies], database, client)
    for name in private:
        # IF EXISTS tolerates the shared client's replay after a lost DROP reply.
        # The exclusive fence excludes same-name replacement throughout cleanup.
        await client.execute(f"DROP TABLE IF EXISTS {db}.{_identifier(name)} SYNC")
    if await _inspect(manifest, database, client):
        raise ValueError("Rebuild cleanup left private copies behind")
    return len(private)


class RebuildPublished(ValueError):
    """The rebuild already replaced a live table; only its retry can finish."""


async def _job_tables(job_id: UUID, database: str, client: _CHClient) -> list[dict[str, str]]:
    return await client.query_all(
        "SELECT name, comment FROM system.tables WHERE database = {database:String} "
        "AND (name IN {live:Array(String)} OR startsWith(name, {prefix:String}))",
        {
            "database": database,
            "live": list(REBUILD_TABLES),
            "prefix": f"{PROVIDER_COPY_PREFIX}{job_id.hex}_",
        },
    )


async def discard_rebuild_copies(
    job_id: UUID,
    *,
    held: Callable[[], bool],
    database: str = SCHEMA,
    ch: _CHClient | None = None,
) -> list[str]:
    """Drop a failed rebuild's private copies, proven unpublished, and return their names.

    Publish's first effect renames a live table to its `_backup` copy and its
    last installs a table commented with the job's marker, so either one shows
    publication already replaced a live table. Every copy must carry the job's id in its
    name and comment before the first DROP; `held` is checked before each.
    """
    database = physical(database)
    db = _identifier(database)
    client = ch or _default_client()
    marker = f"provider-rebuild:{job_id}:"
    copies: list[str] = []
    for row in await _job_tables(job_id, database, client):
        name, comment = str(row["name"]), str(row["comment"])
        if name in REBUILD_TABLES:
            if comment.startswith(marker):
                raise RebuildPublished(name)
            continue
        match = PROVIDER_COPY_NAME.fullmatch(name)
        if match is None or match["job"] != job_id.hex or match["table"] not in REBUILD_TABLES:
            raise ValueError("Discard found a copy it cannot attribute")
        if match["kind"] == "backup":
            raise RebuildPublished(name)
        if not comment.startswith(marker):
            raise ValueError("Discard found a copy this rebuild does not own")
        copies.append(name)
    if copies:
        await _assert_idle(copies, database, client)
    for name in copies:
        if not held():
            raise ConfigurationLockUnavailable("provider_configuration_lock_lost")
        await client.execute(f"DROP TABLE IF EXISTS {db}.{_identifier(name)} SYNC")
    if any(
        str(row["name"]) not in REBUILD_TABLES
        for row in await _job_tables(job_id, database, client)
    ):
        raise ValueError("Discard left rebuild copies behind")
    return copies
