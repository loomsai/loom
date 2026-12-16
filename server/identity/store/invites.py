"""Repository for loom.namespace_invites.

One row per invitation, keyed by (org, namespace, invite_id); `invite_id` is the
SHA-256 of the link's secret. ReplacingMergeTree(version) keeps the newest
state, so an acceptance or a cancellation is a new row with a version past the
last (`next_version`). The caller holds the invitation's claim
(`grant_claims.invite_change`) from its read to that write.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from server.core.ch import own_write_reads
from server.core.repo_base import _CHClient, _default_client
from server.core.versions import next_version
from server.identity.domain.invites import Invite

TABLE = "loom.namespace_invites"
_COLUMNS = (
    "org, namespace, invite_id, email, role, created_by, created_at, expires_at, state, accepted_by"
)


async def put(invite: Invite, *, ch: _CHClient | None = None) -> None:
    client = ch or _default_client()
    row = invite.row()
    row["version"] = await next_version(
        client,
        TABLE,
        {"org": invite.org, "namespace": invite.namespace, "invite_id": invite.invite_id},
    )
    await client.insert(TABLE, [row], settings={"async_insert": 0, "wait_for_async_insert": 1})


async def get(
    org: str, namespace: str, invite_id: str, *, ch: _CHClient | None = None
) -> Invite | None:
    """The invitation's newest state, read past a write another replica just took."""
    with own_write_reads():
        row = await (ch or _default_client()).query_one(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE org = {{org:String}} "
            "AND namespace = {ns:String} AND invite_id = {id:String} LIMIT 1",
            params={"org": org, "ns": namespace, "id": invite_id},
        )
    return Invite.from_row(dict(row)) if row else None


async def open_on(
    org: str,
    namespace: str,
    now: int,
    limit: int,
    *,
    after: tuple[datetime, str] | None = None,
    ch: _CHClient | None = None,
) -> list[Invite]:
    """The namespace's invitations still open at `now` (Unix seconds), newest first,
    from just past `after` (the `created_at` and `invite_id` of the last one read)."""
    keyset = ""
    params: dict[str, Any] = {"org": org, "ns": namespace, "now": now, "limit": limit}
    if after is not None:
        keyset = "AND (created_at, invite_id) < ({at:DateTime64(3, 'UTC')}, {id:String}) "
        params["at"] = after[0]
        params["id"] = after[1]
    with own_write_reads():
        rows: list[dict[str, Any]] = await (ch or _default_client()).query_all(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE org = {{org:String}} "
            "AND namespace = {ns:String} AND state = 'open' AND expires_at > {now:UInt32} "
            f"{keyset}ORDER BY created_at DESC, invite_id DESC LIMIT {{limit:UInt32}}",
            params=params,
        )
    return [Invite.from_row(dict(r)) for r in rows]


async def made_by(org: str, maker: str, *, ch: _CHClient | None = None) -> list[Invite]:
    """Every invitation in `org` that `maker` made, read past a write another replica
    just took."""
    with own_write_reads():
        rows: list[dict[str, Any]] = await (ch or _default_client()).query_all(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE org = {{org:String}} "
            "AND created_by = {maker:String}",
            params={"org": org, "maker": maker},
        )
    return [Invite.from_row(dict(r)) for r in rows]
