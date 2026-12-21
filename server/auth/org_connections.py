"""An org's own OIDC sign-in connections (docs/architecture/security.md, "An org's own
sign-in connection"): rows of Postgres `loom.org_oidc_connections`, which the org's admin
writes with org.sso.set. They exist under the Postgres authority only. With ClickHouse
alone no org has one, nothing here reads a store, and sign-in is the deployment's
(`oauth_login_provider`), as before.

A connection serves (it starts sign-ins on the org's host and closes the org's other ways
in, `sso_only`) only where `serve_refusal` is empty: under the Postgres authority, with org
hosts on, since its IdP calls back on the org's own host, and on a cell that requires SCIM
provisioning for every person only once its org holds a SCIM token of its own
(`org_scim_tokens`), whose SCIM provisions the people the connection signs in.

Each process keeps the rows, the set of orgs with an enabled connection and the set of orgs
that hold a SCIM token as `org_rows` says, so which sign-in a page offers and `sso_only`
read no row per request.
"""

from __future__ import annotations

import dataclasses
import uuid
from collections.abc import Mapping
from typing import Any, TypeGuard

from server.auth import oidc, org_host, org_rows, org_scim_tokens, scim_people
from server.core import pg
from server.core.secrets_at_rest import seal, unseal
from server.core.ttl_cache import TtlCache
from server.settings import settings

SECRET_PURPOSE = "org_oidc_connections.client_secret"
# The roles a sign-in through a connection may carry without its admin group: the grant
# roles below admin.
JIT_ROLES = ("viewer", "writer")
SCIM_REFUSAL = (
    "this cell requires SCIM provisioning for every person; an org's own sign-in "
    "connection needs the org's own SCIM token (org.scim.issue)"
)

_COLUMNS = (
    "org, connection_id::text AS connection_id, issuer, client_id, client_secret_sealed, "
    "email_domains, jit_role, admin_group, enabled, version"
)
_ROWS = f"SELECT {_COLUMNS} FROM loom.org_oidc_connections WHERE org = $1 ORDER BY connection_id"
# `enabled` is outside the key: this reads every row, one per connection configured.
_ENABLED_ORGS = "SELECT DISTINCT org FROM loom.org_oidc_connections WHERE enabled"


@dataclasses.dataclass(frozen=True)
class Connection:
    org: str
    connection_id: str
    issuer: str
    client_id: str
    client_secret_sealed: str = dataclasses.field(repr=False)
    email_domains: tuple[str, ...]
    jit_role: str
    admin_group: str
    enabled: bool
    version: int

    def provider(self) -> oidc.Provider:
        """The IdP this connection signs in through."""
        return oidc.Provider(
            self.issuer,
            self.client_id,
            unseal(SECRET_PURPOSE, self.client_secret_sealed),
            group=self.admin_group,
            tenant=True,
        )

    def admits(self, email: str) -> bool:
        """Whether a first sign-in with verified `email` gets an account: its domain is
        listed, or none is."""
        domain = email.strip().lower().rpartition("@")[2]
        return bool(domain) and (not self.email_domains or domain in self.email_domains)

    def roles(self, claims: dict[str, Any]) -> list[str]:
        """What a sign-in with verified `claims` carries: the org's admin when they list
        the admin group, else the connection's role. Never platform_admin."""
        return ["org_admin"] if oidc.in_group(claims, self.admin_group) else [self.jit_role]


@dataclasses.dataclass(frozen=True)
class Via:
    """The identity provider a sign-in, code or session came through: `org`'s connection
    `connection_id` at `issuer`, or the deployment's own (`Via()`). `version` is the
    connection's at a sign-in's start; only a sign-in in flight keeps it."""

    org: str = ""
    connection_id: str = ""
    issuer: str = ""
    version: int = 0

    @classmethod
    def from_connection(cls, c: Connection) -> Via:
        return cls(c.org, c.connection_id, c.issuer, c.version)

    @classmethod
    def from_pending(cls, pending: Mapping[str, Any]) -> Via:
        """What `pending_fields` wrote into a sign-in in flight."""
        return cls(
            pending.get("connection_org", ""),
            pending.get("connection_id", ""),
            pending.get("connection_issuer", ""),
            int(pending.get("connection_version", 0)),
        )

    def pending_fields(self) -> dict[str, Any]:
        """This, as a sign-in in flight carries it; nothing for the deployment's IdP."""
        if not self.connection_id:
            return {}
        return {
            "connection_org": self.org,
            "connection_id": self.connection_id,
            "connection_issuer": self.issuer,
            "connection_version": self.version,
        }

    @classmethod
    def from_session(cls, record: Mapping[str, Any]) -> Via:
        """The IdP of a code, device grant or refresh grant (`oauth_store`), which keeps the
        connection's id and issuer beside its own org."""
        if not record.get("connection_id"):
            return cls()
        return cls(record["org"], record["connection_id"], record.get("connection_issuer", ""))

    def names(self, c: Connection | None) -> TypeGuard[Connection]:
        """Whether `c` is the connection this names, at the same issuer."""
        return c is not None and (c.connection_id, c.issuer) == (self.connection_id, self.issuer)


# A sign-in or session of the deployment's own IdP.
DEPLOYMENT_IDP = Via()


def _connection(row: Any) -> Connection:
    return Connection(
        org=row["org"],
        connection_id=row["connection_id"],
        issuer=row["issuer"],
        client_id=row["client_id"],
        client_secret_sealed=row["client_secret_sealed"],
        email_domains=tuple(row["email_domains"] or ()),
        jit_role=row["jit_role"],
        admin_group=row["admin_group"],
        enabled=bool(row["enabled"]),
        version=int(row["version"]),
    )


NEEDS_POSTGRES = "an org's own sign-in connection needs the Postgres memory authority"


def deployment_refusal() -> str:
    """Why no org's connection serves on this deployment; '' when an org's may."""
    if not pg.enabled():
        return NEEDS_POSTGRES
    if not org_host.suffix():
        return "an org's own sign-in connection needs org hosts (LOOM_ORG_HOST_SUFFIX)"
    return ""


async def serve_refusal(org: str) -> str:
    """Why `org`'s connection does not serve; '' when it does."""
    return deployment_refusal() or await _scim_refusal(org)


async def _scim_refusal(org: str) -> str:
    """`SCIM_REFUSAL` for an org that holds no live SCIM token of its own on a cell that
    requires SCIM provisioning, where only such an org's connection serves; else ''."""
    if scim_people.requires_provisioning() and org not in await org_scim_tokens.holding_orgs():
        return SCIM_REFUSAL
    return ""


def _count_orgs(n: int) -> None:
    from server.observability import metrics

    metrics.record_org_sso_orgs(n)


_ROWS_CACHE: TtlCache[str, tuple[Connection, ...]] = TtlCache(
    lambda: settings.org_identity_cache_s,
    name="auth.org_connections",
    maxsize=lambda: settings.org_identity_cache_orgs,
)
_STORE = org_rows.OrgRows(
    "sign-in connections",
    rows_sql=_ROWS,
    enabled_orgs_sql=_ENABLED_ORGS,
    make=_connection,
    cache=_ROWS_CACHE,
    gauge=_count_orgs,
)
rows = _STORE.rows
_enabled_orgs = _STORE.enabled_orgs
note_change = _STORE.note_change


async def connection(org: str, connection_id: str) -> Connection | None:
    """`org`'s connection `connection_id`, enabled or not, through the row cache."""
    for c in await rows(org):
        if c.connection_id == connection_id:
            return c
    return None


async def serving(org: str) -> Connection | None:
    """`org`'s enabled connection where connections serve, else None. Reads no row for an
    org the index does not list."""
    if not org or deployment_refusal() or org not in await _enabled_orgs():
        return None
    if await _scim_refusal(org):
        return None
    return next((c for c in await rows(org) if c.enabled), None)


async def sso_only(org: str) -> bool:
    """Whether `org`'s people sign in only through an identity provider: the deployment
    signs in through its own (`oauth_login_provider` oidc), or the org has a serving
    connection. Read from the index, with no row."""
    if settings.oauth_login_provider == "oidc":
        return True
    if not org or deployment_refusal() or org not in await _enabled_orgs():
        return False
    return not await _scim_refusal(org)


async def closed_orgs() -> frozenset[str]:
    """The orgs the deployment's own IdP signs no one in to: those with a serving
    connection. Empty where connections do not serve."""
    if deployment_refusal():
        return frozenset()
    enabled = await _enabled_orgs()
    if scim_people.requires_provisioning():
        return enabled & await org_scim_tokens.holding_orgs()
    return enabled


_INSERT = (
    "INSERT INTO loom.org_oidc_connections (org, connection_id, issuer, client_id, "
    "client_secret_sealed, email_domains, jit_role, admin_group, enabled) "
    f"VALUES ($1, $2::uuid, $3, $4, $5, $6, $7, $8, $9) RETURNING {_COLUMNS}"
)
# A field sent as NULL keeps the stored value, and a blank secret the stored secret.
_UPDATE = (
    "UPDATE loom.org_oidc_connections SET issuer = coalesce($3, issuer), "
    "client_id = coalesce($4, client_id), "
    "client_secret_sealed = coalesce(nullif($5, ''), client_secret_sealed), "
    "email_domains = coalesce($6, email_domains), jit_role = coalesce($7, jit_role), "
    "admin_group = coalesce($8, admin_group), enabled = coalesce($9, enabled), "
    f"version = version + 1 WHERE org = $1 AND connection_id = $2::uuid RETURNING {_COLUMNS}"
)
_DELETE = "DELETE FROM loom.org_oidc_connections WHERE org = $1 AND connection_id = $2::uuid"


def _is_id(connection_id: str) -> bool:
    """Whether `connection_id` reads as a uuid; any other names no row."""
    try:
        uuid.UUID(connection_id)
    except ValueError:
        return False
    return True


class Taken(Exception):
    """The write breaks one of the table's unique keys: `issuer` names the org's
    connection for that issuer, else another connection of the org is enabled."""

    def __init__(self, issuer: bool) -> None:
        super().__init__("issuer" if issuer else "enabled")
        self.issuer = issuer


class NoAdminGroup(Exception):
    """The write would leave a connection enabled with no admin group."""


async def write(
    org: str,
    connection_id: str,
    *,
    issuer: str | None,
    client_id: str | None,
    client_secret: str,
    email_domains: list[str] | None,
    jit_role: str | None,
    admin_group: str | None,
    enabled: bool | None,
) -> Connection | None:
    """Create `org`'s connection (`connection_id` '', every field given) or change one;
    None when the one named is gone. A change keeps each field given as None, and the
    stored secret for a blank `client_secret`. Raises Taken and NoAdminGroup."""
    if connection_id and not _is_id(connection_id):
        return None
    args = (
        issuer,
        client_id,
        seal(SECRET_PURPOSE, client_secret) if client_secret else "",
        email_domains,
        jit_role,
        admin_group,
        enabled,
    )
    try:
        if connection_id:
            row = await pg.fetchrow(_UPDATE, org, connection_id, *args)
        else:
            row = await pg.fetchrow(_INSERT, org, str(uuid.uuid4()), *args)
    except pg.PostgresRefusedError as e:
        if e.constraint == "org_oidc_connections_admin_group":
            raise NoAdminGroup from None
        if e.sqlstate != "23505":  # not a unique key
            raise
        # The (org, issuer) key's default name ends in _issuer_key.
        raise Taken(issuer=e.constraint.endswith("_issuer_key")) from None
    finally:
        note_change(org)
    return None if row is None else _connection(row)


async def delete(org: str, connection_id: str) -> bool:
    """Delete `org`'s connection `connection_id`; whether one was there."""
    if not _is_id(connection_id):
        return False
    try:
        done = await pg.execute(_DELETE, org, connection_id)
    finally:
        note_change(org)
    return done.endswith(" 1")
