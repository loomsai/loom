"""Browser binding for personal provider consent and for a person's own account on a
source worker profile; account authority lives in knowledge."""

from __future__ import annotations

import asyncio
from urllib.parse import urlsplit

from fastapi import APIRouter, FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from pydantic import ValidationError

from server.auth import account_lifecycle, org_host, tenancy
from server.auth.bearer import missing_bearer, verify_bearer_header
from server.auth.context import set_current_auth
from server.auth.oauth_store import PENDING_TTL, token_id
from server.auth.public_url import public_base_url
from server.clients.connected_oauth import OAuthError
from server.core import request_work, write_deadline
from server.core.diagnostics import private_work
from server.knowledge.app import connected_accounts as accounts
from server.knowledge.app import mcp_worker_authorize as worker_accounts
from server.settings import settings

router = APIRouter()


def _cookie(state: str) -> str:
    return "loom_connection_" + token_id(state)[:16]


@router.post("/v1/connect/{kind}/start")
async def start(kind: str, request: Request) -> JSONResponse:
    auth = await verify_bearer_header(request.headers.get("Authorization"))
    if auth is None:
        raise missing_bearer()
    # This route never applies an on-behalf header, including from a trusted caller. The
    # provider calls back on the own host, where the cookie set here would be missing.
    if request.headers.get("X-Loom-On-Behalf-Of") or org_host.current():
        raise accounts.unavailable()
    url, state, binding = await accounts.start(auth, kind)
    redirect = urlsplit(accounts.client(kind).redirect_uri)
    response = JSONResponse({"authorization_url": url}, headers={"Cache-Control": "no-store"})
    response.set_cookie(
        _cookie(state),
        binding,
        max_age=PENDING_TTL,
        path=redirect.path,
        secure=redirect.scheme == "https",
        httponly=True,
        samesite="lax",
    )
    return response


@router.get("/v1/connect/{kind}/callback")
async def callback(kind: str, request: Request) -> Response:
    # Preserve the privacy mark through middleware and access-log completion,
    # including malformed requests whose URL still contains a code or state.
    with request_work.bind(request_work.RequestWork()):
        request_work.mark_mirrored()
        with private_work():
            try:
                async with asyncio.timeout(settings.knowledge_connected_oauth_timeout_s):
                    return await _callback(kind, request)
            except (OAuthError, TimeoutError):
                raise accounts.unavailable() from None


def _prefers_html(accept: str) -> bool:
    """Prefer JSON on ties and wildcards; browsers explicitly prefer HTML."""
    ranges = []
    for part in accept.lower().split(","):
        media, *params = part.strip().split(";")
        quality = 1.0
        for param in params:
            name, _, value = param.strip().partition("=")
            if name == "q":
                try:
                    quality = float(value)
                except ValueError:
                    quality = 0.0
        if not 0 <= quality <= 1:
            quality = 0.0
        ranges.append((media.strip(), quality))

    def quality_for(media: str) -> float:
        family = media.split("/")[0] + "/*"
        matches = [
            (2 if name == media else 1 if name == family else 0, quality)
            for name, quality in ranges
            if name in (media, family, "*/*")
        ]
        return max(matches, default=(-1, 0.0))[1]

    return quality_for("text/html") > quality_for("application/json")


async def _callback(kind: str, request: Request) -> Response:
    query = request.query_params
    if any(len(query.getlist(key)) > 1 for key in ("state", "code", "error")):
        raise accounts.unavailable()
    state = query.get("state", "")
    binding = request.cookies.get(_cookie(state), "")
    _key, pending = await accounts.verified_callback_pending(kind, state, binding)
    if not await tenancy.is_held(pending["org"]):
        raise accounts.unavailable()
    write_deadline.start()  # before the check that admits the org
    await tenancy.check_registry(pending["org"])  # no tokens stored for a refused org
    await accounts.callback(
        kind,
        state,
        binding,
        query.get("code", ""),
        denied=bool(query.get("error")),
    )
    headers = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "Vary": "Accept"}
    response: Response
    if _prefers_html(request.headers.get("accept", "")):
        response = RedirectResponse(
            "/settings/connected-accounts", status_code=302, headers=headers
        )
    else:
        response = JSONResponse({"connected": True}, headers=headers)
    redirect = urlsplit(accounts.client(kind).redirect_uri)
    response.delete_cookie(_cookie(state), path=redirect.path)
    return response


_WORKER_FINISH_PATH = "/v1/worker-connect/finish"
_NO_STORE = {"Cache-Control": "no-store"}
# not a setting: a finish body holds a state of 256 characters and a code of 2,048
_MAX_WORKER_BODY = 4096


def _worker_cookie(state: str) -> str:
    return "loom_worker_connection_" + token_id(state)[:16]


async def _worker_body(request: Request) -> bytes:
    """The request's body, empty past the bound, which no body model accepts."""
    data = bytearray()
    async for chunk in request.stream():
        if len(data) + len(chunk) > _MAX_WORKER_BODY:
            return b""
        data.extend(chunk)
    return bytes(data)


def _worker_answer(status: str, code: int = 200, *, namespace: str | None = None) -> JSONResponse:
    body = {"status": status} | ({"namespace": namespace} if namespace else {})
    return JSONResponse(body, status_code=code, headers=_NO_STORE)


@router.post("/v1/worker-connect/start")
async def worker_start(request: Request) -> JSONResponse:
    """Start the caller's own authorization on a worker profile. Every refusal, of the
    caller, the approval, the profile, the worker or the store, is `unavailable`."""
    arrived = asyncio.get_running_loop().time()
    auth = await verify_bearer_header(request.headers.get("Authorization"))
    if auth is None:
        raise missing_bearer()
    set_current_auth(auth)  # the caller, as an op's transport binds it
    if org_host.current():
        # The finish runs on the own host, where the cookie set here would be missing.
        return _worker_answer("unavailable")
    try:
        body = worker_accounts.StartBody.model_validate_json(await _worker_body(request))
    except ValidationError:
        return _worker_answer("invalid", 400)  # never echoes the body
    # This route never applies an on-behalf header, including from a trusted caller.
    if request.headers.get("X-Loom-On-Behalf-Of"):
        return _worker_answer("unavailable")
    started = await worker_accounts.start(auth, body, arrived=arrived)
    if started is None:
        return _worker_answer("unavailable")
    response = JSONResponse(
        {"status": "ok", "authorization_url": started.authorization_url}, headers=_NO_STORE
    )
    response.set_cookie(
        _worker_cookie(started.state),
        started.cookie,
        max_age=PENDING_TTL,
        path=_WORKER_FINISH_PATH,
        secure=public_base_url(request).startswith("https://"),
        httponly=True,
        samesite="lax",
    )
    return response


@router.post(_WORKER_FINISH_PATH)
async def worker_finish(request: Request) -> JSONResponse:
    """Take the code the browser returned, with the caller's own token and the cookie the
    start set. The body holds the code, so the request is private work throughout."""
    arrived = asyncio.get_running_loop().time()
    with request_work.bind(request_work.RequestWork()):
        request_work.mark_mirrored()
        with private_work():
            auth = await verify_bearer_header(request.headers.get("Authorization"))
            if auth is None:
                raise missing_bearer()
            set_current_auth(auth)  # standing is read from this token, never the cookie
            try:
                body = worker_accounts.FinishBody.model_validate_json(await _worker_body(request))
            except ValidationError:
                return _worker_answer("invalid", 400)  # never echoes the body
            name = _worker_cookie(body.state)
            if request.headers.get("X-Loom-On-Behalf-Of"):
                finished = worker_accounts.Finished("expired")
            else:
                finished = await worker_accounts.finish(
                    auth,
                    body.state,
                    request.cookies.get(name, ""),
                    code=body.code,
                    arrived=arrived,
                )
            response = _worker_answer(finished.status, namespace=finished.namespace)
            # A refused request leaves the attempt and its cookie for the owner.
            if finished.spent:
                response.delete_cookie(name, path=_WORKER_FINISH_PATH)
            return response


def attach(app: FastAPI) -> None:
    account_lifecycle.bind(accounts.stop_subjects)
    app.include_router(router)
