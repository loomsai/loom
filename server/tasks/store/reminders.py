"""The removal of a reminder task just posted: one whose post was cut, or one an erasure
began beside."""

from __future__ import annotations

from server.core.repo_base import _CHClient, _default_client

_ONE_TASK = "WHERE org = {org:String} AND inbox = {inbox:String} AND task_id = {id:UUID}"


async def remove_posted(org: str, inbox: str, task_id: str, *, ch: _CHClient | None = None) -> None:
    """Delete one task's row versions and its events, each inside the (org, inbox) range
    of its table, and wait for every replica: the next pass, or the erasure that began
    meanwhile, then finds neither."""
    ch = ch or _default_client()
    params = {"org": org, "inbox": inbox, "id": task_id}
    settings = {"lightweight_deletes_sync": 2}
    await ch.execute(f"DELETE FROM loom.tasks {_ONE_TASK}", params=params, settings=settings)
    await ch.execute(f"DELETE FROM loom.task_events {_ONE_TASK}", params=params, settings=settings)
