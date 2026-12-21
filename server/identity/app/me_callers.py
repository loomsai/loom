"""Who a `/v1/me/*` caller is and what they hold.

These endpoints authenticate here, not through the operation registry's
role gate: `require_authed_caller` verifies the bearer, `caller_identity`
tolerates dev mode, and `caller_role_on` / `caller_admin_of` read the
caller's live grants under every spelling the directory ties to them.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from fastapi import Request

from server.auth.aliases import lowered
from server.core import pg, pg_grants
from server.core.grant_sql import LIVE_GRANT
from server.identity.domain.read_scope import request_read_narrowed
from server.operations.base import grant_rank
from server.settings import settings

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo


async def caller_admin_of(org: str, namespace: str, subject: str) -> bool:
    """True if `subject` holds an active admin grant on `(org, namespace)`."""
    from server.core.ch import get_client

    subs = await lowered_aliases(org, subject)
    if pg.enabled():
        return await pg_grants.exists(
            "org = $1 AND namespace = $2 AND lower(subject) = ANY($3) AND role = 'admin'"
            f" AND {LIVE_GRANT}",
            org,
            namespace,
            subs,
        )
    row = await get_client().query_one(
        """
        SELECT 1 AS x FROM loom.namespace_grants FINAL
        WHERE org = {org:String}
          AND namespace = {ns:String}
          AND lower(subject) IN {subs:Array(String)}
          AND role = 'admin'
          AND {live}
        LIMIT 1
        """.replace("{live}", LIVE_GRANT),
        params={"org": org, "ns": namespace, "subs": subs},
    )
    return row is not None


def parse_ns_roles(raw: object) -> dict[str, str]:
    """Decode the persisted `ns_roles` JSON map; empty/invalid -> {}."""
    if not raw:
        return {}
    import json as _json

    try:
        val = _json.loads(raw) if isinstance(raw, str) else raw
        return {str(k): str(v) for k, v in val.items()} if isinstance(val, dict) else {}
    except (ValueError, TypeError, AttributeError):
        return {}


async def caller_role_on(org: str, namespace: str, subject: str) -> str | None:
    """Return the caller's highest active role on (org, namespace) — one
    of "viewer" / "writer" / "admin", or None if no active grant. A pending
    join request (status='pending', role = the role asked for) is not one."""
    from server.core.ch import get_client
    from server.core.grant_sql import GRANT_RANK_SQL

    subs = await lowered_aliases(org, subject)
    if pg.enabled():
        rows = await pg.fetch_rows(
            "SELECT role FROM loom.namespace_grants"
            f" WHERE org = $1 AND namespace = $2 AND lower(subject) = ANY($3) AND {LIVE_GRANT}"
            f" ORDER BY {pg_grants.RANK} DESC LIMIT 1",
            org,
            namespace,
            subs,
        )
        row = rows[0] if rows else None
    else:
        row = await get_client().query_one(
            """
            SELECT role
            FROM loom.namespace_grants FINAL
            WHERE org = {org:String}
              AND namespace = {ns:String}
              AND lower(subject) IN {subs:Array(String)}
              AND {live}
            ORDER BY {rank} DESC
            LIMIT 1
            """.replace("{live}", LIVE_GRANT).replace("{rank}", GRANT_RANK_SQL),
            params={"org": org, "ns": namespace, "subs": subs},
        )
    if row is None:
        return None
    r = str(row.get("role") or "")
    return r if grant_rank(r) else None


async def require_authed_caller(request: Request) -> tuple[str, str]:
    """Return (subject, org) for the authenticated caller. Raises 401
    if no valid bearer. In dev mode (auth_required=false, no bearer),
    falls back to a body-supplied identity via the calling endpoint."""
    info = await _authed(request)
    remember_caller(request, info, info.org)
    return info.subject, info.org


async def require_authed_info(request: Request) -> AuthInfo:
    """`require_authed_caller`, returning the verified token itself."""
    info = await _authed(request)
    remember_caller(request, info, info.org)
    return info


async def _authed(request: Request) -> AuthInfo:
    """The verified bearer's principal; 401 when the request carries none."""
    from server.auth.bearer import missing_bearer, verify_bearer_header

    info = await verify_bearer_header(request.headers.get("Authorization"))
    if info is None:
        raise missing_bearer()
    return info


def remember_caller(request: Request, info: AuthInfo, org: str) -> None:
    """The verified caller under the `org` it acted in, for the ledger row the /v1/me
    middleware writes after the response, and its read scope (`remember_read_scope`)."""
    try:
        request.state.loom_caller = (info.subject, org)
    except Exception:  # noqa: BLE001 — a bare test request may carry no state
        pass
    remember_read_scope(request, info)


def remember_read_scope(request: Request, info: AuthInfo | None) -> None:
    """Whether the caller reads below the whole namespace, for the `Server-Timing` the
    /v1/me middleware stamps: `info` is the verified token, None for a request with no
    token on a server that verifies none. These routes bind no request scope, so the
    token alone decides. A request that records nothing is stamped as narrowed."""
    try:
        request.state.loom_read_narrowed = request_read_narrowed(info)
    except Exception:  # noqa: BLE001 — a bare test request may carry no state
        pass


def route_operation(template: str) -> str:
    """The operation a caller-API route is ledgered and tagged as, from its path
    template alone: `/v1/me/service_accounts.create` → `me.service_accounts.create`,
    `/v1/me/set-default-namespace` → `me.set-default-namespace`. A placeholder
    stays as the route declares it, so no value of a request is in the name."""
    tail = template[len("/v1/me/") :].strip("/").replace("/", ".")
    return f"me.{tail}" if tail else "me"


async def tag_route(request: Request) -> None:
    """Router dependency: the handler's ClickHouse statements carry
    `<operation> <request_id>`, the operation of the route the router matched.
    `async`, so the tag is bound in the handler's own context: a plain `def`
    dependency runs in a worker thread, whose binding the handler never sees."""
    from server.core.ch import set_query_tag
    from server.core.logging_config import request_id_var

    operation = route_operation(request.scope["route"].path)
    request_id = request_id_var.get()
    set_query_tag(f"{operation} {request_id}" if request_id else operation)


async def subject_aliases_of(org: str, subject: str) -> list[str]:
    """Every spelling the directory ties to the caller (login handle + verified email), so a
    grant under either spelling counts."""
    from server.auth.aliases import subject_aliases

    return await subject_aliases(org, subject) if org and subject else [subject]


async def made_by_caller(org: str, subject: str, created_by: str) -> bool:
    """Whether `created_by` is the caller under any spelling of theirs."""
    return created_by.lower() in await lowered_aliases(org, subject)


async def lowered_aliases(org: str, subject: str) -> list[str]:
    """The caller's spellings in lower case, matched the way the gate matches a grant."""
    return lowered(await subject_aliases_of(org, subject))


async def caller_identity(request: Request) -> tuple[str, str]:
    """The supplied bearer's identity, or the deliberate no-bearer dev identity."""
    from server.auth.bearer import missing_bearer, verify_bearer_header

    info = await verify_bearer_header(
        request.headers.get("Authorization"), fallback_org=settings.self_signup_org
    )
    if info is None:
        if settings.auth_actually_required():
            raise missing_bearer()
        remember_read_scope(request, None)
        return "you", settings.self_signup_org
    org = info.org if info.org and info.org != "*" else settings.self_signup_org
    remember_caller(request, info, org)
    return info.subject, org


__all__ = [
    "caller_admin_of",
    "caller_identity",
    "caller_role_on",
    "lowered_aliases",
    "made_by_caller",
    "parse_ns_roles",
    "remember_caller",
    "remember_read_scope",
    "require_authed_caller",
    "route_operation",
    "subject_aliases_of",
    "tag_route",
]
