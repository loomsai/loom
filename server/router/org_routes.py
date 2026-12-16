"""The org directory's routes (`server/router/orgs.py`), each for the named cell's own
credential:

- `POST /cells/v1/cells/<cell>/orgs/create`, `.../orgs/update`, `.../orgs/delete`,
  `GET .../orgs/get?name=` and `GET .../orgs?after=&limit=&state=&cell=&origin=`: the
  platform's org administration, for the first cell only, but for a get of an org placed
  on the calling cell;
- `GET .../orgs/changes?after=`: the feed of the calling cell's own orgs;
- `POST .../orgs/claimed`: a cell spends the owner claim of an org placed on it;
- `POST .../orgs/deleted`: a cell posts that it erased an org placed on it;
- `POST .../orgs/backfill`, `.../orgs/reconciled` and `.../orgs/carry`: a cell registers
  the orgs placed on it with no row, records that it read its feed to the end, and posts
  back a row a directory restore rewound.

A refusal answers JSON with `error` and, where a cell acts on it, `code`; a 404 with no
code is a router of an earlier build, which the cell answers as 503.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import datetime
from typing import TYPE_CHECKING, Any, get_args

from starlette.requests import Request
from starlette.responses import JSONResponse

from server.core import cell as cell_state
from server.core import org_names
from server.router import directory, orgs

if TYPE_CHECKING:
    from server.router.app import Router

# What a cell may name: a platform admin's create is origin `admin`, a verified sign-up's
# `self_service`.
_CREATE_ORIGINS = ("admin", "self_service")
_ACTOR_MAX = 512  # not a setting: an audit row's actor is a subject, not a document
_NONCE_MAX = 64  # not a setting: a sign-up link's nonce is 32 random bytes in base64
_CLAIM_TTL_MAX_S = 30 * 86400  # not a setting: org_owner_claim_ttl_hours' upper bound
# A create of the build before owner claims names only the first four.
_CREATE_KEYS = {"name", "display_name", "origin", "actor"}
_CLAIM_KEYS = {"nonce", "owner_claim_sha256", "owner_claim_ttl_s"}
# `any_cell: true` says the first cell hands the owner the placed cell's host, so the org
# may go to a later cell; a first cell of the build before sends no such key, and its
# creates stay on the first cell.
_ANY_CELL = "any_cell"
_BAD_CLAIM = "an owner claim is a SHA-256 in hex and a lifetime in seconds"
_STATES = get_args(org_names.OrgState)


def _refused(
    status: int,
    reason: str,
    *,
    code: str = "",
    retry_after_s: int = 0,
    extra: dict[str, Any] | None = None,
) -> JSONResponse:
    body = {"error": reason, **({"code": code} if code else {}), **(extra or {})}
    headers = {"Retry-After": str(retry_after_s)} if retry_after_s else None
    return JSONResponse(body, status_code=status, headers=headers)


def _int(value: str | None, default: int) -> int | None:
    if value is None:
        return default
    return int(value) if value.isascii() and value.isdigit() and len(value) < 19 else None


def _sha256(value: Any) -> bytes | None:
    """A SHA-256 sent in hex, or None when `value` is not one."""
    if not isinstance(value, str) or len(value) != 64:
        return None
    try:
        return bytes.fromhex(value)
    except ValueError:
        return None


def _claim(body: dict[str, Any]) -> tuple[bytes, int] | None:
    """A create's or reissue's owner claim, (hash, lifetime in seconds), or None when it
    sends none; ValueError when it is malformed."""
    if body.get("owner_claim_sha256") is None:
        return None
    digest, ttl = _sha256(body["owner_claim_sha256"]), body.get("owner_claim_ttl_s")
    if digest is None or type(ttl) is not int or not 0 < ttl <= _CLAIM_TTL_MAX_S:
        raise ValueError(_BAD_CLAIM)
    return digest, ttl


def _nonce_ok(nonce: str) -> bool:
    return len(nonce) <= _NONCE_MAX and nonce.isascii() and nonce.isprintable()


def _text(body: dict[str, Any], key: str, limit: int) -> str | None:
    value = body.get(key)
    if not isinstance(value, str) or "\x00" in value or len(value.encode(errors="replace")) > limit:
        return None
    return value


class OrgRoutes:
    def __init__(self, router: Router, placement_refusal: Callable[[directory.Cell], str]) -> None:
        self._router = router
        self.placement_refusal = placement_refusal

    async def call(
        self, request: Request, work: Callable[[str, str], Awaitable[Any]]
    ) -> JSONResponse:
        """`work(cell, presented)` for the named cell's own credential, its refusals
        answered as JSON."""
        name = request.path_params["cell"]
        presented = await self._router.authenticated(request, name)
        if isinstance(presented, JSONResponse):
            return presented
        try:
            result = await work(name, presented)
        except orgs.OrgRefused as e:
            if e.status == 401:
                self._router.forget_credentials()
            return _refused(
                e.status, e.reason, code=e.code, retry_after_s=e.retry_after_s, extra=e.extra
            )
        except directory.DirectoryUnavailable as e:
            return _refused(503, e.reason, code="BACKEND_UNAVAILABLE")
        return JSONResponse(result)

    async def body(self, request: Request) -> dict[str, Any] | None:
        from server.router.app import json_body

        body = await json_body(request)
        return body if isinstance(body, dict) else None

    async def create(self, request: Request) -> JSONResponse:
        body = await self.body(request)
        allowed = _CREATE_KEYS | _CLAIM_KEYS | {_ANY_CELL}
        if body is None or not _CREATE_KEYS <= set(body) <= allowed:
            return _refused(400, "a create names name, display_name, origin and actor")
        any_cell = body.get(_ANY_CELL, False)
        if type(any_cell) is not bool:
            return _refused(400, "a create's any_cell is true or false")
        name = cell_state.named_org(body["name"])
        shown = _text(body, "display_name", org_names.DISPLAY_NAME_MAX_BYTES)
        actor = _text(body, "actor", _ACTOR_MAX)
        nonce = body.get("nonce", "")
        origin = body["origin"]
        try:
            claim = _claim(body)
        except ValueError:
            return _refused(400, _BAD_CLAIM)
        if name is None or shown is None or actor is None:
            return _refused(400, "a create's name, display_name and actor are text")
        if not isinstance(nonce, str) or not _nonce_ok(nonce):
            return _refused(400, f"a create's nonce is printable ASCII of at most {_NONCE_MAX}")
        if origin not in _CREATE_ORIGINS:
            return _refused(400, f"a create's origin is {' or '.join(_CREATE_ORIGINS)}")
        reason = org_names.chosen_refusal(name, frozenset())
        reason = reason or org_names.display_name_refusal(shown)
        if reason:
            return _refused(400, reason, code="VALIDATION_FAILED")

        async def work(cell: str, presented: str) -> Any:
            return await orgs.create(
                cell,
                presented,
                name=name,
                display_name=shown,
                origin=origin,
                actor=actor,
                refusal=self.placement_refusal,
                nonce=nonce,
                claim=claim,
                any_cell=any_cell,
            )

        return await self.call(request, work)

    async def update(self, request: Request) -> JSONResponse:
        body = await self.body(request)
        keys = {"name", "version", "actor"}
        extra = {
            "display_name",
            "owner_claim_sha256",
            "owner_claim_version",
            "owner_claim_ttl_s",
            "state",
        }
        if body is None or not keys <= set(body) <= keys | extra:
            return _refused(400, "an update names name, version and actor")
        state = body.get("state")
        if state is not None and state not in _STATES:
            return _refused(400, f"an update's state is {' or '.join(_STATES)}")
        name, version = cell_state.named_org(body["name"]), body["version"]
        shown = _text(body, "display_name", org_names.DISPLAY_NAME_MAX_BYTES)
        actor = _text(body, "actor", _ACTOR_MAX)
        claim_version = body.get("owner_claim_version")
        try:
            claim = _claim(body)
        except ValueError:
            return _refused(400, _BAD_CLAIM)
        if name is None or actor is None:
            return _refused(400, "an update's name and actor are text")
        if type(version) is not int or version < 1:
            return _refused(400, "an update's version is a positive integer")
        if claim is not None and (type(claim_version) is not int or claim_version < 1):
            return _refused(400, "a reissued claim names its claim version")
        if body.get("display_name") is not None:
            if shown is None:
                limit = org_names.DISPLAY_NAME_MAX_BYTES
                reason = f"an update's display_name is text of at most {limit} bytes"
                return _refused(400, reason, code="VALIDATION_FAILED")
            if reason := org_names.display_name_refusal(shown):
                return _refused(400, reason, code="VALIDATION_FAILED")
        reissued = None
        if claim is not None and type(claim_version) is int:
            reissued = (claim[0], claim_version, claim[1])

        async def work(cell: str, presented: str) -> Any:
            return await orgs.update(
                cell,
                presented,
                name=name,
                version=version,
                actor=actor,
                display_name=shown if body.get("display_name") is not None else None,
                claim=reissued,
                state=state,
            )

        return await self.call(request, work)

    async def claimed(self, request: Request) -> JSONResponse:
        body = await self.body(request)
        if body is None or set(body) != {"org", "owner_claim_version", "owner_claim_sha256"}:
            return _refused(
                400, "a claimed post names org, owner_claim_version, owner_claim_sha256"
            )
        name, claim_version = cell_state.named_org(body["org"]), body["owner_claim_version"]
        digest = _sha256(body["owner_claim_sha256"])
        if name is None or digest is None or type(claim_version) is not int:
            return _refused(400, "a claimed post names an org, a claim version and a hash")

        async def work(cell: str, presented: str) -> Any:
            return await orgs.claimed(
                cell, presented, name=name, claim_version=claim_version, claim_hash=digest
            )

        return await self.call(request, work)

    async def delete(self, request: Request) -> JSONResponse:
        body = await self.body(request)
        keys = {"name", "actor", "grace_s", "immediate", "reason"}
        if body is None or set(body) != keys:
            return _refused(400, f"a delete names {', '.join(sorted(keys))}")
        name = cell_state.named_org(body["name"])
        actor = _text(body, "actor", _ACTOR_MAX)
        reason = _text(body, "reason", _ACTOR_MAX)
        grace_s, immediate = body["grace_s"], body["immediate"]
        if name is None or actor is None or reason is None:
            return _refused(400, "a delete's name, actor and reason are text")
        if type(grace_s) is not int or grace_s < 0 or type(immediate) is not bool:
            return _refused(400, "a delete's grace_s is a whole number and immediate a boolean")
        if immediate and not reason.strip():
            return _refused(400, "an immediate delete states its reason", code="VALIDATION_FAILED")

        async def work(cell: str, presented: str) -> Any:
            return await orgs.delete(
                cell,
                presented,
                name=name,
                actor=actor,
                grace_s=grace_s,
                immediate=immediate,
                reason=reason,
            )

        return await self.call(request, work)

    async def deleted(self, request: Request) -> JSONResponse:
        body = await self.body(request)
        name = cell_state.named_org(body.get("org")) if body and set(body) == {"org"} else None
        if name is None:
            return _refused(400, "a deleted post names its org")
        return await self.call(request, lambda cell, presented: orgs.deleted(cell, presented, name))

    async def get(self, request: Request) -> JSONResponse:
        name = cell_state.named_org(request.query_params.get("name"))
        if name is None:
            return _refused(400, "a read names an org: ?name=")
        return await self.call(request, lambda cell, presented: orgs.get(cell, presented, name))

    async def list(self, request: Request) -> JSONResponse:
        q = request.query_params
        limit = _int(q.get("limit"), orgs.LIST_MAX)
        after = q.get("after", "")
        if limit is None or limit < 1 or "\x00" in after:
            return _refused(400, "a list's limit is a positive integer")
        filters = {k: q.get(k) or None for k in ("state", "cell", "origin")}
        try:
            before = q.get("unclaimed_before")
            unclaimed_before = datetime.fromisoformat(before) if before else None
        except ValueError:
            return _refused(400, "?unclaimed_before= is an ISO 8601 time")
        if unclaimed_before is not None and unclaimed_before.tzinfo is None:
            return _refused(400, "?unclaimed_before= names its time zone")

        async def work(cell: str, presented: str) -> Any:
            rows = await orgs.list_orgs(
                cell,
                presented,
                after=after,
                limit=limit,
                state=filters["state"],
                cell=filters["cell"],
                origin=filters["origin"],
                unclaimed_before=unclaimed_before,
            )
            return {"orgs": rows}

        return await self.call(request, work)

    async def changes(self, request: Request) -> JSONResponse:
        after = _int(request.query_params.get("after"), 0)
        if after is None:
            return _refused(400, "?after= is a feed seq")
        return await self.call(
            request, lambda cell, presented: orgs.changes(cell, presented, after)
        )

    async def backfill(self, request: Request) -> JSONResponse:
        return await self.call(request, orgs.backfill)

    async def reconciled(self, request: Request) -> JSONResponse:
        body = await self.body(request)
        generation = body.get("generation") if body else None
        if not isinstance(generation, str):
            return _refused(400, "a reconciled post names its generation")

        async def work(cell: str, presented: str) -> Any:
            return {"reconciled": await orgs.reconciled(cell, presented, generation)}

        return await self.call(request, work)

    async def carry(self, request: Request) -> JSONResponse:
        row = _carried(await self.body(request))
        if row is None:
            return _refused(400, "a carry posts org, version and the row's carried fields")
        org = row.pop("org")
        return await self.call(
            request, lambda cell, presented: orgs.carry(cell, presented, org, row)
        )


def _carried(body: dict[str, Any] | None) -> dict[str, Any] | None:
    """A carry's row, or None when it is malformed. A cell of the build before owner claims
    posts no claim columns, and one before suspension no state."""
    keys = {"org", "version", *orgs.CARRIED}
    if body is None or set(body) - {"state"} not in (keys, keys - set(orgs.CLAIM)):
        return None
    if "state" in body and body["state"] not in (*_STATES, *org_names.RETIRED):
        return None
    org, version = cell_state.named_org(body["org"]), body["version"]
    if org is None or type(version) is not int or version < 1:
        return None
    shown = _text(body, "display_name", org_names.DISPLAY_NAME_MAX_BYTES)
    if shown is None or type(body["legacy_name"]) is not bool:
        return None
    if body["origin"] not in get_args(org_names.OrgOrigin):
        return None
    if "owner_claim_version" not in body:
        return {**body, "org": org}
    digest, claim_version = body["owner_claim_sha256"], body["owner_claim_version"]
    if (digest is not None and _sha256(digest) is None) or type(claim_version) is not int:
        return None
    try:
        for k in ("owner_claim_expires_at", "claimed_at"):
            if body[k] is not None:
                datetime.fromisoformat(body[k])
    except (TypeError, ValueError):
        return None
    return {**body, "org": org}
