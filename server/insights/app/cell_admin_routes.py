"""Cell administration routes: capabilities, bot identity and the bounded actions."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from contextlib import asynccontextmanager
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute

from server.auth.context import current_auth_var
from server.auth.jwt import AuthInfo
from server.core.ch import set_query_tag, statement_ceilings, statement_timeout
from server.core.hashing import sha256_value
from server.core.strict_json import decode_json
from server.insights.api.models_cell_admin import (
    MAX_BODY_BYTES,
    CellActionContext,
    CellActionInput,
    CellBlacklistGlobalAddInput,
    CellBlacklistGlobalListInput,
    CellBudgetSetInput,
    CellCapabilitiesInput,
    CellRatelimitNamespaceSetInput,
    CellSettingsHistoryInput,
    CellSettingsListInput,
    CellSettingsSetInput,
    CellSigningKeysListInput,
    CellSigningKeysRetireInput,
    CellSigningKeysRotateInput,
    CellSubjectRevokeInput,
)
from server.insights.app import cell_admin_actions as actions
from server.insights.app import cell_admin_security_actions as security_actions
from server.insights.app.admin_routes import refuse_browser_reach
from server.insights.app.cell_admin_auth import (
    CellRefusal,
    registered_bot_identity,
    require_cell_admin,
    verify_automation,
)
from server.observability import audit

AVAILABLE_ACTIONS = (
    "settings_list",
    "settings_set",
    "settings_history",
    "ratelimit_namespace_set",
    "budget_set",
    "signing_keys_list",
    "signing_keys_rotate",
    "signing_keys_retire",
    "subject_revoke",
    "blacklist_global_add",
    "blacklist_global_list",
)
_REFUSALS = frozenset(
    {
        "automation_required",
        "browser_refused",
        "security_unavailable",
        "short_token_required",
        "cell_unavailable",
        "cell_identity_changed",
        "automation_unprovisioned",
        "automation_identity_changed",
        "automation_key_changed",
        "automation_revoked",
        "invalid_arguments",
    }
)


# The envelope cell.capabilities reports.
ACTION_TIMEOUT_S = 30.0  # not a setting: a coordinator refuses a cell reporting a larger one
MAX_RESPONSE_BYTES = 2 * 1024**2  # not a setting: a coordinator refuses a larger one
# Each ClickHouse statement an action issues, in whatever owner, stops at this time
# and these ceilings: a read past one fails the action instead of running long.
STATEMENT_TIMEOUT_S = 2.0  # not a setting: an action's statements fit ACTION_TIMEOUT_S
STATEMENT_CEILINGS = {
    "max_memory_usage": 256 * 1024**2,
    "max_rows_to_read": 10_000_000,
    "max_bytes_to_read": 1024**3,
    "max_result_rows": 100_000,
    "max_result_bytes": 64 * 1024**2,
}


class CellActionError(ValueError):
    """The action cannot answer within the cell administration envelope."""


def _sent_context(raw: bytes) -> CellActionContext | None:
    try:
        return CellActionContext.model_validate(decode_json(raw.decode())["context"])
    except (ValueError, TypeError, KeyError):
        return None


class _CellActionRoute(APIRoute):
    """An action's refusal before its endpoint runs (the request gate, the request
    model) answers with the same before-business envelope as `_perform`'s refusals,
    so the coordinator records it as no action rather than as unsettled."""

    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        handler = super().get_route_handler()
        action = self.path.rpartition("/cell.")[2]
        if action not in AVAILABLE_ACTIONS:
            return handler

        async def refusing(request: Request) -> Response:
            try:
                return await handler(request)
            except (CellRefusal, RequestValidationError) as error:
                context = _sent_context(await request.body())
                if context is None:
                    raise
                if isinstance(error, CellRefusal):
                    return _refusal(context, action, error)
                invalid = HTTPException(422, detail={"code": "invalid_arguments"})
                return _refusal(context, action, invalid)

        return refusing


cell_admin_router = APIRouter(
    prefix="/v1/admin",
    tags=["admin"],
    dependencies=[Depends(require_cell_admin)],
    route_class=_CellActionRoute,
)


@asynccontextmanager
async def bounded(deadline: float) -> AsyncIterator[None]:
    """The one bounded context every cell action runs its ordinary owners in: the
    action's deadline, and a time limit and ceilings on each ClickHouse statement.
    Postgres statements keep the pool's statement timeout under the same deadline."""
    async with asyncio.timeout_at(deadline):
        with statement_timeout(STATEMENT_TIMEOUT_S), statement_ceilings(**STATEMENT_CEILINGS):
            yield


def _encode(value: Any, maximum: int) -> bytes:
    raw = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode()
    if len(raw) > maximum:
        raise CellActionError("Cell administration response exceeds its allowance")
    return raw


def _intent(body: CellActionInput, action: str) -> None:
    # Only what the client sent: a newer cell's defaulted argument keeps its digest.
    arguments = body.model_dump(mode="json", exclude={"context"}, exclude_unset=True)
    digest = sha256_value({"action": action, "arguments": arguments})
    if digest != body.context.command_digest:
        raise HTTPException(422, detail={"code": "invalid_arguments"})


async def _audit(event: str, actor: str, subject: dict[str, Any]) -> str:
    row_hash = await audit.emit_strict(event, org="-", namespace="-", actor=actor, subject=subject)
    if not row_hash:
        raise CellActionError("Cell administration audit was not confirmed")
    return row_hash


def _refusal(
    context: CellActionContext,
    action: str,
    error: Exception,
    unavailable: str = "security_unavailable",
) -> Response:
    """`unavailable` names an error that is not a refusal: a verification failure
    before the cell is proved, a store or audit failure after."""
    code = (
        error.detail.get("code")
        if isinstance(error, HTTPException) and isinstance(error.detail, dict)
        else unavailable
    )
    if not isinstance(code, str) or code not in _REFUSALS:
        code = "invalid_arguments"
    value = {
        "version": 1,
        "status": "refused",
        "phase": "before_business",
        "context": context.model_dump(),
        "action": action,
        "code": code,
    }
    if isinstance(error, HTTPException):
        status, headers = error.status_code, error.headers
    else:
        status, headers = 503, None
    return Response(
        _encode(value, 2048), status_code=status, headers=headers, media_type="application/json"
    )


async def _perform(
    request: Request,
    body: CellActionInput,
    auth: AuthInfo,
    action: str,
    handler: Callable[..., Awaitable[dict[str, Any]]],
) -> Response:
    deadline = time.monotonic() + ACTION_TIMEOUT_S
    subject = {"context": body.context.model_dump(), "action": action}
    token = current_auth_var.set(auth)
    try:
        async with bounded(deadline):
            unavailable = "security_unavailable"
            try:
                try:
                    refuse_browser_reach(request, "cell administration")
                except HTTPException as error:
                    raise HTTPException(403, detail={"code": "browser_refused"}) from error
                _intent(body, action)
                verified = await verify_automation(auth, body.context, deadline=deadline)
                unavailable = "cell_unavailable"
                set_query_tag("cell.each." + action)
                await actions.check_arguments(body)
                started = await _audit("cell.each_started", verified.auth.subject, subject)
            except Exception as error:  # noqa: BLE001 — only this pre-business block may certify refusal
                return _refusal(body.context, action, error, unavailable)
            # Every failure from this invocation onward remains unsettled to the client.
            result = await handler(body)
            metadata = {
                "version": 1,
                "status": "completed",
                "context": body.context.model_dump(),
                "action": action,
                "started_audit": started,
                "completed_audit": "0" * 64,
            }
            # The completed audit's hash is as long as the placeholder: the answer is
            # known to fit before that audit is written.
            _encode(metadata, 2048)
            _encode({**metadata, "result": result}, MAX_RESPONSE_BYTES)
            metadata["completed_audit"] = await _audit(
                "cell.each_completed",
                verified.auth.subject,
                {**subject, "started_audit": started, "result_digest": sha256_value(result)},
            )
            return Response(
                _encode({**metadata, "result": result}, MAX_RESPONSE_BYTES),
                media_type="application/json",
            )
    finally:
        current_auth_var.reset(token)


@cell_admin_router.post("/cell.capabilities")
async def cell_capabilities(
    body: CellCapabilitiesInput,
    auth: Annotated[AuthInfo, Depends(require_cell_admin)],
) -> Response:
    """Report this verified cell's supported administration actions and fixed limits."""
    deadline = time.monotonic() + ACTION_TIMEOUT_S
    async with bounded(deadline):
        await verify_automation(auth, body.context, deadline=deadline)
        value = {
            "version": 1,
            "context": body.context.model_dump(),
            "actions": list(AVAILABLE_ACTIONS),
            "limits": {
                "action_timeout_s": int(ACTION_TIMEOUT_S),
                "max_body_bytes": MAX_BODY_BYTES,
                "max_response_bytes": MAX_RESPONSE_BYTES,
            },
        }
        return Response(_encode(value, 8192), media_type="application/json")


@cell_admin_router.post("/cell.bot_identity")
async def cell_bot_identity(
    auth: Annotated[AuthInfo, Depends(require_cell_admin)],
) -> dict[str, Any]:
    """Report the calling bot's fresh public identity; it grants no automation purpose."""
    deadline = time.monotonic() + ACTION_TIMEOUT_S
    async with bounded(deadline):
        return await registered_bot_identity(auth)


@cell_admin_router.post("/cell.settings_list")
async def cell_settings_list(
    request: Request,
    body: CellSettingsListInput,
    auth: Annotated[AuthInfo, Depends(require_cell_admin)],
) -> Response:
    """List non-secret settings after fresh cell and automation authorization."""
    return await _perform(request, body, auth, "settings_list", actions.settings_list)


@cell_admin_router.post("/cell.settings_set")
async def cell_settings_set(
    request: Request,
    body: CellSettingsSetInput,
    auth: Annotated[AuthInfo, Depends(require_cell_admin)],
) -> Response:
    """Change one live setting and confirm its completed cell administration audits."""
    return await _perform(request, body, auth, "settings_set", actions.settings_set)


@cell_admin_router.post("/cell.settings_history")
async def cell_settings_history(
    request: Request,
    body: CellSettingsHistoryInput,
    auth: Annotated[AuthInfo, Depends(require_cell_admin)],
) -> Response:
    """Read the newest changes of one live setting in this verified cell."""
    return await _perform(request, body, auth, "settings_history", actions.settings_history)


@cell_admin_router.post("/cell.ratelimit_namespace_set")
async def cell_ratelimit_namespace_set(
    request: Request,
    body: CellRatelimitNamespaceSetInput,
    auth: Annotated[AuthInfo, Depends(require_cell_admin)],
) -> Response:
    """Change a namespace-label rate override through the cell's ordinary limiter."""
    return await _perform(
        request, body, auth, "ratelimit_namespace_set", actions.ratelimit_namespace_set
    )


@cell_admin_router.post("/cell.budget_set")
async def cell_budget_set(
    request: Request,
    body: CellBudgetSetInput,
    auth: Annotated[AuthInfo, Depends(require_cell_admin)],
) -> Response:
    """Change one latency budget through this verified cell's ordinary budget owner."""
    return await _perform(request, body, auth, "budget_set", actions.budget_set)


@cell_admin_router.post("/cell.signing_keys_list")
async def cell_signing_keys_list(
    request: Request,
    body: CellSigningKeysListInput,
    auth: Annotated[AuthInfo, Depends(require_cell_admin)],
) -> Response:
    """List public signing-key metadata after fresh cell and automation authorization."""
    return await _perform(
        request, body, auth, "signing_keys_list", security_actions.signing_keys_list
    )


@cell_admin_router.post("/cell.signing_keys_rotate")
async def cell_signing_keys_rotate(
    request: Request,
    body: CellSigningKeysRotateInput,
    auth: Annotated[AuthInfo, Depends(require_cell_admin)],
) -> Response:
    """Rotate a signing key through the ordinary cell owner and return public metadata."""
    return await _perform(
        request, body, auth, "signing_keys_rotate", security_actions.signing_keys_rotate
    )


@cell_admin_router.post("/cell.signing_keys_retire")
async def cell_signing_keys_retire(
    request: Request,
    body: CellSigningKeysRetireInput,
    auth: Annotated[AuthInfo, Depends(require_cell_admin)],
) -> Response:
    """Retire one signing key through this verified cell's ordinary retirement checks."""
    return await _perform(
        request, body, auth, "signing_keys_retire", security_actions.signing_keys_retire
    )


@cell_admin_router.post("/cell.blacklist_global_add")
async def cell_blacklist_global_add(
    request: Request,
    body: CellBlacklistGlobalAddInput,
    auth: Annotated[AuthInfo, Depends(require_cell_admin)],
) -> Response:
    """Add one exact global blacklist pattern with the verified bot as its author."""
    return await _perform(
        request, body, auth, "blacklist_global_add", security_actions.blacklist_global_add
    )


@cell_admin_router.post("/cell.subject_revoke")
async def cell_subject_revoke(
    request: Request,
    body: CellSubjectRevokeInput,
    auth: Annotated[AuthInfo, Depends(require_cell_admin)],
) -> Response:
    """Revoke one exact global subject through the ordinary subject revocation owner."""
    return await _perform(request, body, auth, "subject_revoke", security_actions.subject_revoke)


@cell_admin_router.post("/cell.blacklist_global_list")
async def cell_blacklist_global_list(
    request: Request,
    body: CellBlacklistGlobalListInput,
    auth: Annotated[AuthInfo, Depends(require_cell_admin)],
) -> Response:
    """List exact-global blacklist rows and report whether more rows exist."""
    return await _perform(
        request, body, auth, "blacklist_global_list", security_actions.blacklist_global_list
    )
