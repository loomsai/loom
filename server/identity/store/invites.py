"""Repository for loom.namespace_invites.

One row per invitation, keyed by (org, namespace, invite_id); `invite_id` is the
SHA-256 of the link's secret. ReplacingMergeTree(version) keeps the newest
state, so an acceptance or a cancellation is a new row with a version past the
last (`next_version`). The caller holds the invitation's claim
(`grant_claims.invite_change`) from its read to that write.

Under the Postgres authority the invitations are rows of the Postgres table, rewritten in
place (`server.identity.store.pg_invites`, schemas/pg_migrations/092_namespace_invites.sql),
copied from ClickHouse at the upgrade's boot (`copy_step`); ClickHouse-only keeps the
ClickHouse table.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import Any

from server.core import governance_journal, mode_steps, pg
from server.core.ch import own_write_reads
from server.core.repo_base import _CHClient, _default_client
from server.core.versions import next_version
from server.identity.domain.invites import Invite
from server.identity.store import pg_invites

TABLE = "loom.namespace_invites"
_COLUMNS = (
    "org, namespace, invite_id, email, role, created_by, created_at, expires_at, state, accepted_by"
)


async def put(invite: Invite, *, ch: _CHClient | None = None) -> None:
    """The invitation's row, journalled (`governance_journal.governed_write`). Under
    Postgres one the table cannot store is refused before the journal reads or records
    anything."""
    if pg.enabled():
        pg_invites.refuse(invite)
    await governance_journal.governed_write(TABLE, [invite.row()], lambda: _put(invite, ch=ch))


async def _put(invite: Invite, *, ch: _CHClient | None) -> None:
    if pg.enabled():
        await pg_invites.put(invite)
        return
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
    if pg.enabled():
        return await pg_invites.get(org, namespace, invite_id)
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
    if pg.enabled():
        return await pg_invites.open_on(org, namespace, now, limit, after=after)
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
    if pg.enabled():
        return await pg_invites.made_by(org, maker)
    with own_write_reads():
        rows: list[dict[str, Any]] = await (ch or _default_client()).query_all(
            f"SELECT {_COLUMNS} FROM {TABLE} FINAL WHERE org = {{org:String}} "
            "AND created_by = {maker:String}",
            params={"org": org, "maker": maker},
        )
    return [Invite.from_row(dict(r)) for r in rows]


# -- the one-time step of the upgrade's boot (`boot.MODE_STEPS`) ---------------------------

STEP = pg_invites.STEP
_COPY_PAGE = 5000  # not a setting: one read and one transaction of a step run once


def copy_step(ch: _CHClient) -> mode_steps.Step:
    """The one-time step that copies the invitations from ClickHouse into Postgres, a page of
    keys at a time from the last key copied. It leaves out no saga's scope: the one erasure
    step that reaches an invitation under Postgres, a user erasure's
    `pg_invites.forget_maker`, takes the user's name off the invitations it reads in
    Postgres when the saga resumes, so a copied invitation of an unfinished saga's user is
    still reached. It clears nothing: no build reads ClickHouse's rows under the Postgres
    authority, and its TTL drops them."""

    async def page(after: list[str] | None) -> mode_steps.Page:
        key = None if after is None else mode_steps.key_of(after)
        rows = await _copy_page(ch, key, _COPY_PAGE)
        if not rows:
            return mode_steps.Page(None, None)
        last = rows[-1]
        cursor = None
        if len(rows) == _COPY_PAGE:
            # As hex, so a NUL in a ClickHouse key cannot fail the cursor's jsonb write.
            cursor = mode_steps.cursor([last["org"], last["namespace"], last["invite_id"]])
        return mode_steps.Page(lambda conn: pg_invites.copy_rows(conn, rows), cursor)

    return mode_steps.Step(page)


async def _copy_page(
    ch: _CHClient, after: Sequence[str] | None, limit: int
) -> list[dict[str, Any]]:
    """The next `limit` invitations after the key `after`, in key order: those the table's
    TTL still keeps, up to a week past their expiry, so a user erasure still finds the ones
    its user made."""
    org, namespace, invite_id = after or ("", "", "")
    return await ch.query_all(
        f"SELECT {_COLUMNS} FROM {TABLE} FINAL "
        "WHERE (org > {org:String} OR (org = {org:String} AND (namespace > {ns:String} "
        "OR (namespace = {ns:String} AND invite_id > {id:String})))) "
        f"AND toDateTime(expires_at) + INTERVAL {pg_invites.KEPT_DAYS} DAY > now() "
        "ORDER BY org, namespace, invite_id LIMIT {limit:UInt32}",
        params={"org": org, "ns": namespace, "id": invite_id, "limit": limit},
    )
