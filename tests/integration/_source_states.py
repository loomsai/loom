"""A document source's stored sync state, read and rewritten where the server under test
keeps it: a `knowledge_source:<name>` row of `loom.code_index_state` on ClickHouse, a
head of `loom.cursors` in Postgres mode. In Postgres mode both leave the maps keyed by
document (`DOCUMENT_MAPS`, rows of `loom.cursor_entries`) as they are: they read and
change the head's fields alone."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

from server.core import pg
from server.knowledge.domain.sources import STATE_KEY_PREFIX, SYNC_STATE_CONSUMER
from server.knowledge.store.sources import state_row
from tests.integration._resources import in_postgres

_HEAD = (
    "SELECT source_id, value, detail FROM loom.cursors "
    "WHERE org = $1 AND consumer = $2 AND namespace = $3 AND scope = $4"
)
# The id of the active source registered under a name: the Postgres head's.
_REGISTERED = (
    "SELECT source_id::text FROM loom.knowledge_sources "
    "WHERE org = $1 AND namespace = $2 AND name = $3 AND active"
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
        head = in_postgres(
            lambda conn: conn.fetchrow(_HEAD, org, SYNC_STATE_CONSUMER, namespace, name)
        )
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
        in_postgres(lambda conn: _rewrite_head(conn, org, namespace, name, change))
        return
    value, text = _row(ch_client, org, namespace, name)
    detail = change(dict(json.loads(text)) if text else {})
    ch_client.insert(
        "loom.code_index_state",
        [[org, namespace, f"{STATE_KEY_PREFIX}{name}", value, json.dumps(detail)]],
        column_names=["org", "namespace", "state_key", "state_value", "detail"],
    )


def _row(ch_client: Any, org: str, namespace: str, name: str) -> tuple[str, str]:
    rows = ch_client.query(
        "SELECT state_value, detail FROM loom.code_index_state FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND state_key = {key:String}",
        parameters={"org": org, "ns": namespace, "key": f"{STATE_KEY_PREFIX}{name}"},
    ).result_rows
    return (str(rows[0][0]), str(rows[0][1])) if rows else ("", "")


async def _rewrite_head(
    conn: Any,
    org: str,
    namespace: str,
    name: str,
    change: Callable[[dict[str, Any]], dict[str, Any]],
) -> None:
    head = await conn.fetchrow(_HEAD, org, SYNC_STATE_CONSUMER, namespace, name)
    if head is not None:
        source_id, value = head["source_id"], head["value"]
        detail = dict(json.loads(head["detail"])) if head["detail"] else {}
    else:
        # A state is read by the id of the source it was written for: the registry's.
        registered = await conn.fetchval(_REGISTERED, org, namespace, name)
        source_id, value, detail = registered or name, "", {}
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
