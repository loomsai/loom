"""A document source registry row seeded where the server keeps it (an add needs a
reachable store to probe), and the retirement state read back. ClickHouse fills the columns
a seed leaves out; under the Postgres authority the registry is a Postgres head
(`server/knowledge/store/pg_sources.py`), so the row ClickHouse stored is copied there."""

from __future__ import annotations

import json
import uuid
from typing import Any

from server.core import pg
from server.knowledge.app.sources_boot import SOURCES
from server.knowledge.store import pg_sources
from tests.integration._resources import in_postgres

NAME = "design-decks"
CONFIG = {"folder_ids": ["1AbCdEfGhIjKlMnOp"], "include": ["slides"]}

_STORED = (
    f"SELECT {', '.join(SOURCES.columns)} FROM loom.knowledge_sources FINAL"
    " WHERE org = {org:String} AND namespace = {ns:String} AND name = {name:String}"
)


def seed_source(
    ch: Any, org: str, ns: str, name: str = NAME, credential: str = "not-a-sealed-value"
) -> None:
    put_source(
        ch,
        {
            "org": org,
            "namespace": ns,
            "name": name,
            # Its own id: Postgres keeps one source per (org, source_id).
            "source_id": str(uuid.uuid4()),
            "kind": "gdrive",
            "config_json": json.dumps(CONFIG),
            "credential_enc": credential,
            "created_by": "alice",
            "active": True,
        },
    )


def put_source(ch: Any, row: dict[str, Any]) -> None:
    """Register `row` ({column: value}) over its name's row, as a later version would."""
    ch.insert("loom.knowledge_sources", [list(row.values())], column_names=list(row))
    if not pg.enabled():
        return
    key = {"org": row["org"], "ns": row["namespace"], "name": row["name"]}
    stored = list(ch.query(_STORED, parameters=key).named_results())

    async def copy(conn: Any) -> None:
        async with conn.transaction():
            await conn.execute(
                f"DELETE FROM {pg_sources.TABLE} WHERE org = $1 AND namespace = $2 AND name = $3",
                *key.values(),
            )
            assert await pg_sources.copy(conn, stored) == 1, key

    in_postgres(copy)


def retirement(
    ch: Any, org: str, ns: str, columns: str = "active, credential_enc"
) -> list[tuple[Any, ...]]:
    """Each source row of the namespace as its `columns`, read where the server keeps it."""
    if pg.enabled():
        rows = in_postgres(
            lambda conn: conn.fetch(
                f"SELECT {columns} FROM {pg_sources.TABLE} WHERE org = $1 AND namespace = $2",
                org,
                ns,
            )
        )
    else:
        rows = ch.query(
            f"SELECT {columns} FROM loom.knowledge_sources FINAL"
            " WHERE org = {org:String} AND namespace = {ns:String}",
            parameters={"org": org, "ns": ns},
        ).result_rows
    return [tuple(r) for r in rows]
