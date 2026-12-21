"""Durable deduplication and narrowly scoped removal of inbox notice events (a budget
warning, a live source its checklist refused)."""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any

from server.core import pg
from server.core.repo_base import _CHClient, _default_client

# Under Postgres, one row per notice sent (`loom.budget_warning_claims`, which every kind
# of notice shares: an event id names its kind). A claim also deletes the org's rows from
# before the previous day: no notice of theirs is still owed.
_CLAIM = """
    WITH expired AS (
        DELETE FROM loom.budget_warning_claims WHERE org = $1 AND day < $3::date - 1
    )
    INSERT INTO loom.budget_warning_claims (org, event_id, day) VALUES ($1, $2, $3)
    ON CONFLICT DO NOTHING
    RETURNING 1
"""
_RELEASE = "DELETE FROM loom.budget_warning_claims WHERE org = $1 AND event_id = $2 AND day = $3"


async def claim(org: str, event_id: str, day: date) -> bool:
    """Whether this call won the notice's send: of every process that reaches the send
    of one event, one claims it."""
    return await pg.fetchval(_CLAIM, org, uuid.UUID(event_id), day) is not None


async def release(org: str, event_id: str, day: date) -> None:
    """Give a claim back, so a later check sends the notice again."""
    await pg.execute(_RELEASE, org, uuid.UUID(event_id), day)


async def event_seqs(
    org: str, inbox: str, event_id: str, event: str, *, ch: _CHClient | None = None
) -> set[int]:
    ch = ch or _default_client()
    rows = await ch.query_all(
        "SELECT seq FROM loom.task_events "
        "WHERE org = {org:String} AND inbox = {inbox:String} AND task_id = {id:UUID} "
        "AND event = {event:String} LIMIT 2 SETTINGS select_sequential_consistency = 1",
        params={"org": org, "inbox": inbox, "id": event_id, "event": event},
    )
    return {int(row["seq"]) for row in rows}


async def insert_event(row: dict[str, Any], *, ch: _CHClient | None = None) -> bool:
    """Read back a deduplicated insert; retry with a fresh token if no row landed."""
    ch = ch or _default_client()
    event_id = str(row["task_id"])
    settings = {
        "async_insert": 0,
        "wait_for_async_insert": 1,
        "insert_deduplication_token": event_id,
    }
    await ch.insert("loom.task_events", [row], settings=settings)
    seqs = await event_seqs(row["org"], row["inbox"], event_id, row["event"], ch=ch)
    if not seqs:
        settings["insert_deduplication_token"] = f"{event_id}:{uuid.uuid4().hex}"
        await ch.insert("loom.task_events", [row], settings=settings)
        seqs = await event_seqs(row["org"], row["inbox"], event_id, row["event"], ch=ch)
    return int(row["seq"]) in seqs


async def remove_event(row: dict[str, Any], *, ch: _CHClient | None = None) -> None:
    """An erasure reaching the observation invalidates only this delivery's row."""
    ch = ch or _default_client()
    await ch.execute(
        "DELETE FROM loom.task_events WHERE org = {org:String} AND inbox = {inbox:String} "
        "AND task_id = {id:UUID} AND seq = {seq:UInt64} AND event = {event:String}",
        params={
            "org": row["org"],
            "inbox": row["inbox"],
            "id": str(row["task_id"]),
            "seq": row["seq"],
            "event": row["event"],
        },
        settings={"lightweight_deletes_sync": 2},
    )
