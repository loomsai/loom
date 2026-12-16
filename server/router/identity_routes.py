"""The email-to-org index's routes (`server/router/identity.py`), each a POST of a JSON
body for the named cell's own credential, so no email is ever in a URL:

- `.../identity/lookup` {email}: a cell's platform sign-in reads the orgs an email
  reaches, a later cell only its own;
- `.../identity/personal_org` {email}: the first cell's shared-host sign-in makes the
  email's personal org;
- `.../identity/add` {rows: [{email, org, role, verified}], t0?}, `.../identity/remove`
  {email, org} and `.../identity/check` {email, org}: an org's own cell writes its rows and
  asks what admits an email to the org (`owner`, the owner row of a personal org; `domain`,
  a domain the org verified);
- `.../identity/reconcile_begin` {org} and `.../identity/reconcile_finish` {org, t0,
  keep_owner}: a cell's reconcile pass over one of its orgs;
- `.../identity/domain_claim` {org, domain}, `.../identity/domains` {org} and
  `.../identity/domain_release` {org, domain}: an org's own cell records a mail domain the
  org verified, lists the org's, or releases one.

Each is under `/cells/v1/cells/<cell>`. A router of an earlier build answers them 404 with
no code, which the cell answers as for an unreachable router. Each path's check of its body
(`PATHS`, and `IdentityRoutes` for `personal_org`) answers the work to run for the calling
cell (`OrgRoutes.call`) or why the body is refused.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import Any

from starlette.requests import Request
from starlette.responses import JSONResponse

from server.core import cell as cell_state
from server.core import mail_domains
from server.router import identity
from server.router.org_routes import OrgRoutes

# The work a checked body runs for the calling cell: (cell, credential presented) to answer.
Work = Callable[[str, str], Awaitable[Any]]


def _email(value: Any) -> str | None:
    """`value` when it reads as an email: text of at most EMAIL_MAX_BYTES with an `@`."""
    if not isinstance(value, str) or "\x00" in value or "@" not in value:
        return None
    return value if len(value.encode(errors="replace")) <= identity.EMAIL_MAX_BYTES else None


def _time(value: Any) -> datetime | None:
    """An ISO 8601 time with its zone, or None."""
    try:
        at = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return at if at is not None and at.tzinfo is not None else None


def _entry(value: Any) -> identity.Entry | None:
    if not isinstance(value, dict) or set(value) != {"email", "org", "role", "verified"}:
        return None
    email, org = _email(value["email"]), cell_state.named_org(value["org"])
    if email is None or org is None or value["role"] not in identity.ROLES:
        return None
    if type(value["verified"]) is not bool:
        return None
    return identity.Entry(email, org, value["role"], value["verified"])


def _email_org(body: dict[str, Any]) -> tuple[str, str] | None:
    if set(body) != {"email", "org"}:
        return None
    email, org = _email(body["email"]), cell_state.named_org(body["org"])
    return (email, org) if email is not None and org is not None else None


def _lookup(body: dict[str, Any]) -> Work | str:
    email = _email(body.get("email")) if set(body) == {"email"} else None
    if email is None:
        return "a lookup posts an email"

    async def work(cell: str, presented: str) -> Any:
        return await identity.lookup(cell, presented, email)

    return work


def _add(body: dict[str, Any]) -> Work | str:
    rows = body.get("rows")
    t0 = _time(body.get("t0")) if body.get("t0") is not None else None
    entries = [_entry(r) for r in rows] if isinstance(rows, list) else []
    if (
        not set(body) <= {"rows", "t0"}
        or not 0 < len(entries) <= identity.ADD_MAX
        or None in entries
        or (body.get("t0") is not None and t0 is None)
    ):
        return (
            f"an add posts 1 to {identity.ADD_MAX} rows of email, org, role and verified, "
            "and an optional t0 with its time zone"
        )
    posted = [e for e in entries if e is not None]

    async def work(cell: str, presented: str) -> Any:
        return {"written": await identity.add(cell, presented, posted, t0)}

    return work


def _remove(body: dict[str, Any]) -> Work | str:
    if (pair := _email_org(body)) is None:
        return "a remove posts an email and an org"

    async def work(cell: str, presented: str) -> Any:
        return {"removed": await identity.remove(cell, presented, *pair)}

    return work


def _check(body: dict[str, Any]) -> Work | str:
    if (pair := _email_org(body)) is None:
        return "a check posts an email and an org"

    async def work(cell: str, presented: str) -> Any:
        return {"admissions": await identity.check(cell, presented, *pair)}

    return work


def _org_domain(body: dict[str, Any]) -> tuple[str, str] | None:
    """The org and the domain, normalized as a cell normalizes it."""
    if set(body) != {"org", "domain"}:
        return None
    org, domain = cell_state.named_org(body["org"]), body["domain"]
    if org is None or mail_domains.normalized(domain) != domain:
        return None
    return org, domain


def _domain_claim(body: dict[str, Any]) -> Work | str:
    pair = _org_domain(body)
    if pair is None or pair[1] in mail_domains.PUBLIC:  # no org verifies a public one
        return "a domain claim posts an org and a normalized domain no public mail provider serves"

    async def work(cell: str, presented: str) -> Any:
        return {"verified_at": (await identity.domain_claim(cell, presented, *pair)).isoformat()}

    return work


def _domains(body: dict[str, Any]) -> Work | str:
    org = cell_state.named_org(body.get("org")) if set(body) == {"org"} else None
    if org is None:
        return "a domain list posts an org"

    async def work(cell: str, presented: str) -> Any:
        return {"domains": await identity.domains(cell, presented, org)}

    return work


def _domain_release(body: dict[str, Any]) -> Work | str:
    if (pair := _org_domain(body)) is None:
        return "a domain release posts an org and a normalized domain"

    async def work(cell: str, presented: str) -> Any:
        return {"released": await identity.domain_release(cell, presented, *pair)}

    return work


def _reconcile_begin(body: dict[str, Any]) -> Work | str:
    org = cell_state.named_org(body.get("org")) if set(body) == {"org"} else None
    if org is None:
        return "a reconcile begins with its org"

    async def work(cell: str, presented: str) -> Any:
        return {"t0": (await identity.reconcile_begin(cell, presented, org)).isoformat()}

    return work


def _reconcile_finish(body: dict[str, Any]) -> Work | str:
    ok = set(body) == {"org", "t0", "keep_owner"}
    org = cell_state.named_org(body.get("org")) if ok else None
    t0, keep_owner = _time(body.get("t0")), body.get("keep_owner")
    if org is None or t0 is None or type(keep_owner) is not bool:
        return "a reconcile finishes with its org, its t0 and keep_owner"

    async def work(cell: str, presented: str) -> Any:
        removed = await identity.reconcile_finish(cell, presented, org, t0, keep_owner=keep_owner)
        return {"removed": removed}

    return work


# Every path but `personal_org`, whose check `IdentityRoutes` holds: it places an org.
PATHS: dict[str, Callable[[dict[str, Any]], Work | str]] = {
    "lookup": _lookup,
    "add": _add,
    "remove": _remove,
    "check": _check,
    "reconcile_begin": _reconcile_begin,
    "reconcile_finish": _reconcile_finish,
    "domain_claim": _domain_claim,
    "domains": _domains,
    "domain_release": _domain_release,
}


def _refused(status: int, reason: str) -> JSONResponse:
    return JSONResponse({"error": reason}, status_code=status)


class IdentityRoutes:
    """`POST .../identity/{path}`: the path's check of its body, then its work for the
    calling cell, answered as an org route is."""

    def __init__(self, org_routes: OrgRoutes) -> None:
        self._org_routes = org_routes
        self._paths = {**PATHS, "personal_org": self._personal_org}

    def _personal_org(self, body: dict[str, Any]) -> Work | str:
        """A personal org is placed as the org routes place any new org."""
        email = _email(body.get("email")) if set(body) == {"email"} else None
        if email is None:
            return "a personal org's create posts an email"
        refusal = self._org_routes.placement_refusal

        async def work(cell: str, presented: str) -> Any:
            return await identity.personal_org(cell, presented, email, refusal)

        return work

    async def route(self, request: Request) -> JSONResponse:
        check = self._paths.get(request.path_params["path"])
        if check is None:
            return _refused(404, "the router answers no such path")
        body = await self._org_routes.body(request)
        if body is None:
            return _refused(400, "an identity call posts a JSON object")
        work = check(body)
        if isinstance(work, str):
            return _refused(400, work)
        return await self._org_routes.call(request, work)
