"""A document source's stored sync state, read and rewritten where the server under test
keeps it: a `knowledge_source:<name>` row of `loom.code_index_state` on ClickHouse, a
head of `loom.cursors` in Postgres mode. In Postgres mode both leave the maps keyed by
document (`DOCUMENT_MAPS`, rows of `loom.cursor_entries`) as they are: they read and
change the head's fields alone."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Coroutine
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from server.core import pg
from server.knowledge.domain.sources import STATE_KEY_PREFIX, SYNC_STATE_CONSUMER
from server.knowledge.store.sources import state_row
from server.settings import settings

_HEAD = (
    "SELECT source_id, value, detail FROM loom.cursors "
    "WHERE org = $1 AND consumer = $2 AND namespace = $3 AND scope = $4"
)
_PUT_HEAD = """
INSERT INTO loom.cursors (org, consumer, namespace, scope, source_id, value, detail, status,
    last_synced_at, verified_gap_s)
VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10)
ON CONFLICT (org, consumer, namespace, scope) DO UPDATE SET
    source_id = EXCLUDED.source_id, value = EXCLUDED.value, detail = EXCLUDED.detail,
    status = EXCLUDED.status, last_synced_at = EXCLUDED.last_synced_at,
    verified_gap_s = EXCLUDED.verified_gap_s, updated_at = clock_timestamp()
"""


def stored_detail(ch_client: Any, org: str, namespace: str, name: str) -> dict[str, Any]:
    """The `detail` of the sync state stored under `name` in the namespace, {} when none
    is. `name` is a source's name, or its id under its mirror."""
    if pg.enabled():
        head = _blocking(_head(org, namespace, name))
        text = head["detail"] if head else ""
    else:
        text = _row(ch_client, org, namespace, name)[1]
    return dict(json.loads(text)) if text else {}


def rewrite_detail(
    ch_client: Any,
    org: str,
    namespace: str,
    name: str,
    change: Callable[[dict[str, Any]], dict[str, Any]],
) -> None:
    """Store `change(detail)` as the detail of the sync state under `name`, its stamp
    kept, as a turn that wrote it would; a state not stored yet starts from {}."""
    if pg.enabled():
        _blocking(_rewrite_head(ch_client, org, namespace, name, change))
        return
    value, text = _row(ch_client, org, namespace, name)
    detail = change(dict(json.loads(text)) if text else {})
    ch_client.insert(
        "loom.code_index_state",
        [[org, namespace, f"{STATE_KEY_PREFIX}{name}", value, json.dumps(detail)]],
        column_names=["org", "namespace", "state_key", "state_value", "detail"],
    )


def _blocking(work: Coroutine[Any, Any, Any]) -> Any:
    """`work` run to its end on a loop of its own, as the sync ClickHouse client's calls
    are, from a sync or an async test alike."""
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, work).result()


def _row(ch_client: Any, org: str, namespace: str, name: str) -> tuple[str, str]:
    rows = ch_client.query(
        "SELECT state_value, detail FROM loom.code_index_state FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND state_key = {key:String}",
        parameters={"org": org, "ns": namespace, "key": f"{STATE_KEY_PREFIX}{name}"},
    ).result_rows
    return (str(rows[0][0]), str(rows[0][1])) if rows else ("", "")


async def _head(org: str, namespace: str, name: str) -> Any:
    import asyncpg

    conn = await asyncpg.connect(settings.pg_dsn)
    try:
        return await conn.fetchrow(_HEAD, org, SYNC_STATE_CONSUMER, namespace, name)
    finally:
        await conn.close()


async def _rewrite_head(
    ch_client: Any,
    org: str,
    namespace: str,
    name: str,
    change: Callable[[dict[str, Any]], dict[str, Any]],
) -> None:
    import asyncpg

    conn = await asyncpg.connect(settings.pg_dsn)
    try:
        head = await conn.fetchrow(_HEAD, org, SYNC_STATE_CONSUMER, namespace, name)
        if head is not None:
            source_id, value = head["source_id"], head["value"]
            detail = dict(json.loads(head["detail"])) if head["detail"] else {}
        else:
            # A state is read by the id of the source it was written for: the registry's.
            source_id, value, detail = _registered(ch_client, org, namespace, name), "", {}
        row = state_row(source_id, value, change(detail))
        await conn.execute(
            _PUT_HEAD,
            org,
            SYNC_STATE_CONSUMER,
            namespace,
            name,
            row.source_id,
            row.value,
            row.detail,
            row.status,
            row.last_synced_at,
            row.verified_gap_s,
        )
    finally:
        await conn.close()


def _registered(ch_client: Any, org: str, namespace: str, name: str) -> str:
    rows = ch_client.query(
        "SELECT toString(source_id) FROM loom.knowledge_sources FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND name = {name:String} "
        "AND active",
        parameters={"org": org, "ns": namespace, "name": name},
    ).result_rows
    return str(rows[0][0]) if rows else name
