"""An org's own end-user token issuers (docs/architecture/security.md, "An org's own
end-user issuers"): rows of Postgres `loom.org_token_issuers`, which the org's admin writes
with org.issuers.set. A token whose `iss` is one of an org's enabled rows and whose `org`
claim is that org verifies with the keys at the row's `jwks_url`, as a token of a
platform end-user issuer (`jwt_end_user_issuers_json`) does. The rows exist under the
Postgres authority only: with ClickHouse alone nothing here reads a store, and end-user
issuers are the deployment's alone, as before.

Each process keeps the rows and the set of orgs with an enabled issuer as `org_rows` says,
so a token naming an org outside the set is refused with no read.

A row's `required_claims` are claim conditions (`server.core.claim_conditions`) every token
of the issuer must meet. A previous build ignores them, so org.issuers.set writes a
non-empty set only once every live process runs `ISSUER_CONDITIONS_MIGRATION`.
"""

from __future__ import annotations

import dataclasses
import logging
from typing import Any, Final

from server.auth import org_rows
from server.core import claim_conditions, pg
from server.core.ttl_cache import TtlCache
from server.settings import settings

log = logging.getLogger(__name__)

NEEDS_POSTGRES = "an org's own token issuers need the Postgres memory authority"
# Every process that sees an org's tokens reads its rows and fetches each row's key set,
# so one org's rows stay few.
# not a setting: org.issuers.set's description and security.md state the number
MAX_PER_ORG = 20
# The statement-free migration a build that enforces required claim conditions carries
# (schemas/migrations/268_issuer_conditions_gate.sql).
ISSUER_CONDITIONS_MIGRATION: Final = 268

_COLUMNS = "org, issuer, jwks_url, audiences, enabled, version, required_claims"
_ROWS = f"SELECT {_COLUMNS} FROM loom.org_token_issuers WHERE org = $1 ORDER BY issuer"
# `enabled` is outside the key: this reads every row, one per issuer configured.
_ENABLED_ORGS = "SELECT DISTINCT org FROM loom.org_token_issuers WHERE enabled"


def deployment_accepts(issuer: str) -> bool:
    """Whether the deployment accepts tokens of `issuer` itself: Loom's own, a trusted or a
    platform end-user issuer. An org's row never names one."""
    return issuer in settings.trusted_issuers() or issuer in settings.end_user_issuers()


@dataclasses.dataclass(frozen=True)
class OrgIssuer:
    org: str
    issuer: str
    jwks_url: str
    audiences: tuple[str, ...]
    enabled: bool
    version: int
    # None: the stored conditions cannot be read, and every token of the issuer is refused.
    required_claims: claim_conditions.Conditions | None = ()

    def signs_for(self, org: str) -> bool:
        """Whether this issuer's tokens may name `org`: its own org alone."""
        return org == self.org

    def audience(self) -> list[str]:
        """The `aud` values its tokens may carry: its own, else the deployment's."""
        return list(self.audiences) or [settings.jwt_audience]


def _issuer(row: Any) -> OrgIssuer:
    try:
        conditions = claim_conditions.parse(row["required_claims"], what=row["issuer"])
    except ValueError:
        log.warning(
            "org issuer %r of %r: required_claims cannot be read", row["issuer"], row["org"]
        )
        conditions = None
    return OrgIssuer(
        org=row["org"],
        issuer=row["issuer"],
        jwks_url=row["jwks_url"],
        audiences=tuple(row["audiences"] or ()),
        enabled=bool(row["enabled"]),
        version=int(row["version"]),
        required_claims=conditions,
    )


def _count_orgs(n: int) -> None:
    from server.observability import metrics

    metrics.record_org_issuer_orgs(n)


_ROWS_CACHE: TtlCache[str, tuple[OrgIssuer, ...]] = TtlCache(
    lambda: settings.org_identity_cache_s,
    name="auth.org_issuers",
    maxsize=lambda: settings.org_identity_cache_orgs,
)
_STORE = org_rows.OrgRows(
    "token issuers",
    rows_sql=_ROWS,
    enabled_orgs_sql=_ENABLED_ORGS,
    make=_issuer,
    cache=_ROWS_CACHE,
    gauge=_count_orgs,
)
rows = _STORE.rows
_enabled_orgs = _STORE.enabled_orgs
note_change = _STORE.note_change


async def for_token(org: str, issuer: str) -> OrgIssuer | None:
    """`org`'s enabled issuer `issuer`, or None. Reads no row for an org the index does not
    list, and nothing with ClickHouse alone. Raises 503 (BackendUnavailableError, or
    pg's when the rows cannot be read)."""
    if not pg.enabled() or org not in await _enabled_orgs():
        return None
    return next((i for i in await rows(org) if i.enabled and i.issuer == issuer), None)


class TooMany(Exception):
    """The org has `MAX_PER_ORG` issuers already; a new one is refused."""


# Two creates of one org wait for each other, so the count below sees the other's row.
_LOCK = "SELECT pg_advisory_xact_lock(hashtextextended('loom.org_token_issuers/' || $1::text, 0))"
# A field sent as NULL keeps the stored value on a change and takes its default on a
# create. A create past MAX_PER_ORG inserts nothing and returns no row.
_UPSERT = (
    "INSERT INTO loom.org_token_issuers AS t "
    "(org, issuer, jwks_url, audiences, enabled, required_claims) "
    "SELECT $1::text, $2::text, $3::text, coalesce($4::text[], '{}'), coalesce($5::bool, true), "
    "coalesce($7::jsonb, '{}'::jsonb) "
    "WHERE (SELECT count(*) FROM loom.org_token_issuers "
    "WHERE org = $1 AND issuer <> $2) < $6 "
    "ON CONFLICT (org, issuer) DO UPDATE SET jwks_url = $3, "
    "audiences = coalesce($4, t.audiences), enabled = coalesce($5, t.enabled), "
    "required_claims = coalesce($7, t.required_claims), "
    f"version = t.version + 1 RETURNING {_COLUMNS}"
)
# A change that names no jwks_url: a create needs one.
_UPDATE = (
    "UPDATE loom.org_token_issuers SET audiences = coalesce($3, audiences), "
    "enabled = coalesce($4, enabled), required_claims = coalesce($5::jsonb, required_claims), "
    f"version = version + 1 WHERE org = $1 AND issuer = $2 RETURNING {_COLUMNS}"
)
_DELETE = "DELETE FROM loom.org_token_issuers WHERE org = $1 AND issuer = $2"


async def write(
    org: str,
    issuer: str,
    *,
    jwks_url: str | None,
    audiences: list[str] | None,
    enabled: bool | None,
    required_claims: dict[str, str] | None,
) -> OrgIssuer | None:
    """Create `org`'s issuer `issuer` or change it; a field given as None keeps its value,
    or takes its default on a create (`required_claims`: `{}`, which also clears them).
    None when no `jwks_url` is given and the org has no such issuer to change. Raises
    TooMany for a create past `MAX_PER_ORG`."""
    try:
        if jwks_url is None:
            row = await pg.fetchrow(_UPDATE, org, issuer, audiences, enabled, required_claims)
        else:
            async with pg.transaction() as conn:
                await conn.execute(_LOCK, org)
                row = await conn.fetchrow(
                    _UPSERT,
                    org,
                    issuer,
                    jwks_url,
                    audiences,
                    enabled,
                    MAX_PER_ORG,
                    required_claims,
                )
            if row is None:
                raise TooMany
    finally:
        note_change(org)
    return None if row is None else _issuer(row)


async def delete(org: str, issuer: str) -> bool:
    """Delete `org`'s issuer `issuer`; whether one was there."""
    try:
        done = await pg.execute(_DELETE, org, issuer)
    finally:
        note_change(org)
    return done.endswith(" 1")
