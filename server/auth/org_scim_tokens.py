"""An org's own SCIM tokens (docs/architecture/security.md, "An org's own SCIM token"): rows
of Postgres `loom.org_scim_tokens`, which the org's admin writes with org.scim.issue and
org.scim.revoke. They exist under the Postgres authority only; with ClickHouse alone SCIM
takes the cell's token (`LOOM_SCIM_TOKEN`) and nothing here reads a store.

A token is served only on its org's host, which names the org its row is read under, and
each SCIM request reads that row, so a revoked token stops at once. The set of orgs that
hold a live token is kept as `org_rows` keeps the org identity index, for at most
`org_identity_cache_s`: an org's own sign-in connection serves on a cell that requires SCIM
provisioning only for these (`org_connections.serve_refusal`), and where provisioning is
required an org's active users admit only while it holds one (`scim_people`).
"""

from __future__ import annotations

import hashlib
import logging
import secrets

from server.auth import org_host, org_rows
from server.core import pg
from server.core.polled_copy import PolledCopy

log = logging.getLogger(__name__)

# What a token starts with, so a secret scanner and a person can tell it from the cell's.
PREFIX = "lsco_"

_LIVE = (
    "SELECT EXISTS (SELECT 1 FROM loom.org_scim_tokens "
    "WHERE org = $1 AND token_hash = $2 AND revoked_at IS NULL)"
)
_LIVE_ORGS = "SELECT DISTINCT org FROM loom.org_scim_tokens WHERE revoked_at IS NULL"
_REVOKE_ONE = (
    "UPDATE loom.org_scim_tokens SET revoked_at = clock_timestamp() "
    "WHERE org = $1 AND token_hash = $2 AND revoked_at IS NULL"
)
_REVOKE_ALL = (
    "UPDATE loom.org_scim_tokens SET revoked_at = clock_timestamp() "
    "WHERE org = $1 AND revoked_at IS NULL"
)


def id_of(token: str) -> str:
    """The id a token is stored and revoked under: the SHA-256 of its text."""
    return hashlib.sha256(token.encode()).hexdigest()


async def _read_live_orgs() -> frozenset[str]:
    return frozenset(str(r["org"]) for r in await pg.fetch(_LIVE_ORGS))


_INDEX: PolledCopy[frozenset[str]] = PolledCopy("org SCIM token index", _read_live_orgs, log)


async def holding_orgs() -> frozenset[str]:
    """The orgs that hold a live token, kept as the org identity index is
    (`org_rows.kept_orgs`)."""
    return await org_rows.kept_orgs(_INDEX, "SCIM tokens")


async def holds_token(org: str) -> bool:
    """Whether `org` holds a live token, from the set `holding_orgs` keeps."""
    return pg.enabled() and org in await holding_orgs()


async def org_of(presented: str) -> str | None:
    """The org whose live token `presented` is, read on that org's host alone; None
    anywhere else, under ClickHouse-only, or for a token that is not one."""
    org = org_host.current()
    if not org or not pg.enabled() or not presented.startswith(PREFIX):
        return None
    live = await pg.fetchval(_LIVE, org, id_of(presented))
    return org if live else None


async def issue(org: str) -> tuple[str, str]:
    """A new token of `org`, stored as its id: the token, shown once, and its id."""
    from server.auth import authz

    token = PREFIX + secrets.token_hex(32)
    token_id = id_of(token)
    with authz.identity_write(org):  # the org's person decisions read its users from now on
        try:
            await pg.execute(
                "INSERT INTO loom.org_scim_tokens (org, token_hash) VALUES ($1, $2)", org, token_id
            )
        finally:
            _INDEX.note_change()
    return token, token_id


async def revoke(org: str, token_id: str) -> int:
    """Revoke `org`'s live token `token_id`, or every live token of the org when it is '':
    how many it revoked."""
    from server.auth import authz

    with authz.identity_write(org):  # its active users admit nobody once none is live
        try:
            if token_id:
                done = await pg.execute(_REVOKE_ONE, org, token_id)
            else:
                done = await pg.execute(_REVOKE_ALL, org)
        finally:
            _INDEX.note_change()
    return int(done.split()[-1])
