"""loom.read_receipts and loom.read_receipts_private: one row per item an agent read's
answer carried, with the revision the read held. Identifiers and a hash only: no content
and no query text."""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from server.core.ch_writes import async_insert_settings
from server.core.datetimes import naive_utc_now_seconds
from server.core.naming import SENTINEL, named
from server.core.repo_base import _CHClient
from server.memory.domain.read_receipts import Item, Noted
from server.settings import settings

TABLE = "loom.read_receipts"
# The receipts of an answer that read a mirror, ran as private work or served a reserved
# name: filed under each item's namespace, as in TABLE, which refuses those names.
PRIVATE_TABLE = "loom.read_receipts_private"

# The migration that creates TABLE (tests/unit/test_read_receipts.py ties it to the file).
MIGRATION = 122
# The migration that adds the reader, source and leg columns and creates PRIVATE_TABLE.
# Every receipt write waits until each live replica is at it: an older replica's erasure
# knows neither the private table nor the person and audience a row names.
MIGRATION_V2 = 276  # tests/unit/test_read_receipts.py ties it to the file


@dataclass(frozen=True)
class Reader:
    """Who read, and in which request and run: the same on every row of one answer."""

    org: str
    operation: str
    request_id: str = ""
    run_id: str = ""
    actor: str = ""
    token_id: str = ""
    agent: str = ""
    user_id: str = ""
    session_id: str = ""
    # The client the request named, '' when it named none: a label, not an identity.
    consumer: str = ""
    # The record time of a read that carried a time field, in epoch nanoseconds; 0 for
    # a read of today's state.
    as_of_ns: int = 0
    # The bot principal behind the read, '' for none.
    bot: str = ""
    # The person the read was made for: `unmapped:<id>` for an upstream user a trusted
    # caller named (`server.auth.unmapped_person`), '' for none.
    person: str = ""
    # The principals the answer reached (`user:<p>`, `group:<g>`, ...).
    audience: tuple[str, ...] = ()


def build_rows(
    reader: Reader, served: Sequence[tuple[Item, Noted]], *, private: bool = False
) -> list[dict[str, Any]]:
    """The rows of one answer: each item under the namespace that holds it, each with an
    id of its own. A private row keeps no content hash: the private store holds which item
    was read, never a value that could confirm what it says."""
    now = naive_utc_now_seconds()
    audience = list(reader.audience)
    return [
        {
            "receipt_id": uuid.uuid4(),
            "ts": now,
            "org": reader.org,
            "namespace": item.namespace,
            "kind": item.kind,
            "item_key": item.key,
            "version": int(noted.version),
            "content_sha256": "" if private else noted.sha256,
            "doc_version": int(noted.doc_version),
            "chunk_idx": int(item.chunk_idx),
            "operation": reader.operation,
            "request_id": reader.request_id,
            "run_id": reader.run_id or SENTINEL,
            "actor": reader.actor,
            "token_id": reader.token_id,
            "agent": named(reader.agent, wildcard=True) or SENTINEL,
            "user_id": reader.user_id or SENTINEL,
            "session_id": reader.session_id or SENTINEL,
            "consumer": reader.consumer,
            "as_of_ns": int(reader.as_of_ns),
            "bot": reader.bot,
            "person": reader.person,
            "audience": audience,
            "source_id": item.source_id,
            "leg": item.leg,
            "credential_mode": item.credential_mode,
            "op_digest": item.op_digest,
            "rows": int(item.rows),
            "bytes": int(item.bytes),
        }
        for item, noted in served
    ]


async def insert(
    rows: list[dict[str, Any]], *, table: str = TABLE, ch: _CHClient | None = None
) -> None:
    """Write the read batch's rows to `table` (TABLE or PRIVATE_TABLE) in the background
    window: no read waits on them."""
    from server.core.repo_base import _default_client

    await (ch or _default_client()).insert(
        table, rows, settings=async_insert_settings(background=True)
    )


async def insert_cursor(rows: list[dict[str, Any]], *, ch: _CHClient | None = None) -> None:
    """Write a position's receipt and wait for it: the caller answers that it is kept, and
    reads it back on the next call. A request waits on it, so it takes the request window
    (`async_insert_settings()`), not the read batch's background one."""
    from server.core.repo_base import _default_client

    await (ch or _default_client()).insert(TABLE, rows, settings=async_insert_settings())


async def cursor_watermark(
    org: str, namespace: str, kind: str, item_key: str, actor: str, *, ch: _CHClient | None = None
) -> int:
    """The highest version of `actor`'s receipts of one item inside the receipt retention
    (`retention_read_receipts_days`): the newest position kept for it, 0 for none. A read
    bound by it holds exactly the rows retention keeps, whatever whole monthly parts still
    hold past it. One range of the sort key."""
    from server.core.repo_base import _default_client

    row = await (ch or _default_client()).query_one(
        """
        SELECT max(version) AS watermark
        FROM loom.read_receipts
        WHERE org = {org:String} AND namespace = {ns:String} AND kind = {kind:String}
          AND item_key = {key:String} AND actor = {actor:String}
          AND ts >= now() - toIntervalDay({ttl:UInt32})
        """,
        {
            "org": org,
            "ns": namespace,
            "kind": kind,
            "key": item_key,
            "actor": actor,
            "ttl": settings.retention_read_receipts_days,
        },
    )
    return int((row or {}).get("watermark") or 0)


# The most items one request match names: the hits of a report's search reference.
MATCH_ITEMS = 20  # not a setting: the bound the report's wire field states


async def request_items(
    org: str,
    namespace: str,
    request_id: str,
    actor: str,
    items: Sequence[tuple[str, str]],
    *,
    ch: _CHClient | None = None,
) -> set[tuple[str, str]]:
    """The `(kind, item_key)` pairs among the first `MATCH_ITEMS` of `items` that a read
    of the last day served in the namespace under `request_id` to `actor`. Each pair is
    one prefix of the sort key cut to a day. The version is not compared: a receipt
    holds the version of the row the answer's text came from, which can differ from the
    one on the wire. No item, no statement."""
    from server.core.repo_base import _default_client

    pairs = list(dict.fromkeys((str(kind), str(key)) for kind, key in items))[:MATCH_ITEMS]
    if not pairs:
        return set()
    rows = await (ch or _default_client()).query_all(
        """
        SELECT kind, item_key
        FROM loom.read_receipts
        WHERE org = {org:String} AND namespace = {ns:String}
          AND (kind, item_key) IN {items:Array(Tuple(String, String))}
          AND ts >= now() - INTERVAL 1 DAY
          AND request_id = {rid:String} AND actor = {actor:String}
        LIMIT 1 BY kind, item_key
        LIMIT {n:UInt32}
        """,
        params={
            "org": org,
            "ns": namespace,
            "items": pairs,
            "rid": request_id,
            "actor": actor,
            "n": MATCH_ITEMS,
        },
    )
    return {(str(r["kind"]), str(r["item_key"])) for r in rows}


async def keys_served_to_run(
    org: str, namespace: str, run_id: str, since: datetime, n: int, *, ch: _CHClient | None = None
) -> list[str]:
    """The memory keys reads labelled with `run_id` served in the namespace since `since`,
    newest first, at most `n`: what a session's start pack, prompt recalls and file
    context showed it. By `run_id` alone (`run_id_bloom_idx`): an `OR session_id` would
    read the namespace's receipts of the whole month."""
    from server.core.repo_base import _default_client

    rows = await (ch or _default_client()).query_all(
        """
        SELECT item_key, max(ts) AS last_ts
        FROM loom.read_receipts
        WHERE org = {org:String} AND namespace = {ns:String} AND kind = 'memory'
          AND run_id = {run:String} AND ts >= {since:DateTime}
        GROUP BY item_key
        ORDER BY last_ts DESC
        LIMIT {n:UInt32}
        """,
        params={"org": org, "ns": namespace, "run": run_id, "since": since, "n": n},
    )
    return [str(r["item_key"]) for r in rows]


async def keys_read_in_session(
    org: str,
    namespace: str,
    keys: Sequence[str],
    since: datetime,
    *,
    session_id: str,
    run_id: str,
    ch: _CHClient | None = None,
) -> set[str]:
    """Those of `keys` (at most `MATCH_ITEMS`) a read served in the namespace since `since`
    under the session or its run. Only a named id matches: a read that named no session or
    run is stored under `'-'`, which is no one's. No key or no named id, no statement."""
    from server.core.repo_base import _default_client

    wanted = list(dict.fromkeys(keys))[:MATCH_ITEMS]
    ids = {col: v for col, v in (("session_id", named(session_id)), ("run_id", named(run_id))) if v}
    if not wanted or not ids:
        return set()
    # The column names are the literals above; the ids are bound.
    either = " OR ".join(f"{col} = {{{col}:String}}" for col in ids)
    rows = await (ch or _default_client()).query_all(
        f"""
        SELECT DISTINCT item_key FROM loom.read_receipts
        WHERE org = {{org:String}} AND namespace = {{ns:String}} AND kind = 'memory'
          AND item_key IN {{keys:Array(String)}} AND ts >= {{since:DateTime}}
          AND ({either})
        LIMIT {{n:UInt32}}
        """,
        params={"org": org, "ns": namespace, "keys": wanted, "since": since, "n": len(wanted)}
        | ids,
    )
    return {str(r["item_key"]) for r in rows}
