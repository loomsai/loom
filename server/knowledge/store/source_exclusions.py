"""The exclusion lists of document sources: one row per source in the erased sync-state
table, under the source's own `(org, namespace)`. The key names the source, the value is
the id of the source the list was written for, and the detail is the list
(`domain.source_exclusions`). A list whose value is not the id of the source that holds
the name now belongs to a source that was removed, and is nobody's. Under the Postgres
authority the lists are rows of loom.knowledge_source_exclusions (`pg_source_exclusions`),
and the ClickHouse rows the first boot copied stay where they were.
"""

from __future__ import annotations

from typing import NamedTuple

from server.core import pg
from server.core.repo_base import _CHClient, _default_client
from server.knowledge.domain.source_exclusions import STATE_KEY_PREFIX, state_key
from server.knowledge.store import pg_source_exclusions

TABLE = "loom.code_index_state"


class StoredList(NamedTuple):
    # The id of the source the list was written for.
    source_id: str
    # The list as stored; '' for an empty one.
    detail: str


async def read(
    org: str, namespace: str, names: list[str], *, ch: _CHClient | None = None
) -> dict[str, StoredList]:
    """{name: its stored list} of the sources among `names` that have a row: one
    statement on the table's sorting key, whatever the number of sources."""
    if not names:
        return {}
    if pg.enabled():
        rows = await pg_source_exclusions.read(org, namespace, names)
        return {str(r["name"]): StoredList(str(r["source_id"]), str(r["detail"])) for r in rows}
    keys = sorted({state_key(name) for name in names})
    rows = await (ch or _default_client()).query_all(
        "SELECT state_key, state_value, detail FROM loom.code_index_state FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND state_key IN {keys:Array(String)} LIMIT {limit:UInt32}",
        params={"org": org, "ns": namespace, "keys": keys, "limit": len(keys)},
    )
    return {
        str(r["state_key"]).removeprefix(STATE_KEY_PREFIX): StoredList(
            str(r.get("state_value") or ""), str(r.get("detail") or "")
        )
        for r in rows
    }


async def write(
    org: str,
    namespace: str,
    name: str,
    *,
    source_id: str,
    detail: str,
    ch: _CHClient | None = None,
) -> None:
    """A full version row; the namespace's sources lease serializes its writers. An
    empty `detail` with no `source_id` is the row a removed source leaves. Under the
    Postgres authority the name's row is rewritten in place."""
    if pg.enabled():
        await pg_source_exclusions.write(org, namespace, name, source_id=source_id, detail=detail)
        return
    await (ch or _default_client()).insert(
        TABLE,
        [
            {
                "org": org,
                "namespace": namespace,
                "state_key": state_key(name),
                "state_value": source_id,
                "detail": detail,
            }
        ],
    )
