"""Fresh positive authority for a cell's registered automation administrator."""

from __future__ import annotations

import asyncio
import json
import math
import ssl
import time
from dataclasses import dataclass
from typing import Any, cast
from urllib.parse import quote, urlsplit

import httpx
import jwt
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from fastapi import HTTPException, Request

from server.auth import keyring, machines, revocation
from server.auth.jwt import AuthInfo
from server.clients._http import new_client
from server.core import cell, cell_router
from server.core.cell_identity import IDENTITY_BYTES, is_text, is_thumbprint
from server.core.ch import set_query_tag
from server.core.strict_json import StrictJSONError, decode_json
from server.insights.api.models_cell_admin import CellTargetContext
from server.insights.app.admin_routes import require_admin
from server.operations.base import Role
from server.settings import settings
from server.settings.catalog import is_http_url

# The time a token must have left when an action arrives: ACTION_TIMEOUT_S in
# server/insights/app/cell_admin_routes.py, which imports this module, plus the round trip.
TOKEN_FLOOR_S = 35  # not a setting: a coordinator dispatches only with this much left


@dataclass(frozen=True)
class AutomationBinding:
    cell: str
    deployment_id: str
    name: str
    thumbprint: str


@dataclass(frozen=True)
class VerifiedCellAdmin:
    auth: AuthInfo
    binding: AutomationBinding


@dataclass(frozen=True)
class RegisteredBot:
    auth: AuthInfo
    cell: str
    deployment_id: str
    name: str
    thumbprint: str


def _refuse(code: str, status: int = 403) -> HTTPException:
    return HTTPException(status_code=status, detail={"code": code})


def _principal(auth: AuthInfo | None) -> AuthInfo:
    if (
        not settings.auth_actually_required()
        or not isinstance(auth, AuthInfo)
        or auth.is_service_account is not True
        or not auth.has_role(Role.PLATFORM_ADMIN)
        or auth.namespaces not in ((), ("*",))
        or any(
            (
                auth.ns_roles,
                auth.write_namespaces,
                auth.impersonated_by,
                auth.read_scope,
                auth.read_user_id,
                auth.parents,
                auth.parent_subjects,
                auth.parent_iats,
                auth.creator,
                auth.session_id,
                auth.first_party,
                auth.agent_principal,
                auth.saves_to,
            )
        )
    ):
        raise _refuse("automation_required")
    if not auth.subject.startswith("sa:") or not auth.subject[3:] or not auth.token_id:
        raise _refuse("automation_required")
    return auth


class CellRefusal(HTTPException):
    """A refusal of the request gate, before any cell action runs."""


async def require_cell_admin(request: Request) -> AuthInfo:
    """Require a bot and strict JSON before a cell action can do business work."""
    try:
        principal = _principal(await require_admin(request))
    except HTTPException as error:
        # A 503 (verification unavailable) may pass on retry; any other is not a bot.
        code = "security_unavailable" if error.status_code == 503 else "automation_required"
        raise CellRefusal(error.status_code, detail={"code": code}, headers=error.headers) from None
    # The front-door middleware caps bytes; retain raw fields for duplicate detection.
    try:
        decode_json((await request.body()).decode("utf-8"))
    except (StrictJSONError, UnicodeError):
        raise CellRefusal(400, detail={"code": "invalid_arguments"}) from None
    return principal


def _security_fresh(auth: AuthInfo) -> None:
    ages = (keyring.snapshot_age_seconds(), revocation.snapshot_age_seconds())
    if (
        not keyring.loaded()
        or not revocation.loaded()
        or any(
            not math.isfinite(age) or age < 0 or age > settings.jwt_revocation_max_stale_seconds
            for age in ages
        )
    ):
        raise _refuse("security_unavailable", 503)
    # The lifetime is capped, not the time left: a replica whose clock is behind the
    # minting one's sees more than the lifetime left. One ahead of it by more than the
    # coordinator's dispatch margin sees under TOKEN_FLOOR_S and refuses, settled.
    now = time.time()
    if (
        type(auth.issued_at) is not int
        or type(auth.expires_at) is not int
        or not 0 < auth.expires_at - auth.issued_at <= machines.MIN_TOKEN_TTL
        or auth.issued_at > now + settings.jwt_leeway_seconds  # the verify's clock-skew allowance
        or auth.expires_at - now < TOKEN_FLOOR_S
    ):
        raise _refuse("short_token_required")


def _live_cell() -> tuple[str, str]:
    if not settings.cell or not cell.rows_read() or cell.mode() != "enforced" or cell.gate_reason():
        raise _refuse("cell_unavailable", 503)
    return settings.cell, cell.deployment_id()


def _accepted(context: CellTargetContext) -> None:
    if (context.expected_cell, context.expected_deployment_id) != _live_cell():
        raise _refuse("cell_identity_changed")


def _router_base() -> str:
    """The router's base URL as the cell's other router calls use it
    (`server.core.cell_router.router_url`), with no credentials, query or fragment."""
    raw = settings.cell_router_url
    try:
        parsed = urlsplit(raw)
        valid = (
            is_http_url(raw)
            and parsed.port != 0
            and parsed.username is None  # a password comes with a username
            and "\\" not in raw
            and " " not in raw  # httpx refuses the other control characters
        )
    except ValueError:
        valid = False
    if not valid or not settings.cell_router_token:
        raise _refuse("automation_unprovisioned", 409)
    return cell_router.router_url()


def _pair(value: Any) -> tuple[str, str]:
    if not isinstance(value, dict) or not {"name", "thumbprint"} <= value.keys():
        raise ValueError("Invalid automation metadata")
    name, thumbprint = value["name"], value["thumbprint"]
    if not is_text(name, IDENTITY_BYTES) or not is_thumbprint(thumbprint):
        raise ValueError("Invalid automation metadata")
    return name, thumbprint


def _binding(payload: bytes, context: CellTargetContext) -> AutomationBinding:
    value = decode_json(payload.decode("utf-8"))
    if (
        not isinstance(value, dict)
        or not {"version", "cell", "deployment_id", "automation", "recovery"} <= value.keys()
        or type(value["version"]) is not int
        or value["version"] != 1
    ):
        raise ValueError("Invalid automation metadata")
    automation, recovery = _pair(value["automation"]), _pair(value["recovery"])
    if automation[0] == recovery[0] or automation[1] == recovery[1]:
        raise ValueError("Automation and recovery must be distinct")
    if (value["cell"], value["deployment_id"], automation[0]) != (
        context.expected_cell,
        context.expected_deployment_id,
        context.expected_bot,
    ):
        raise _refuse("automation_identity_changed")
    return AutomationBinding(value["cell"], value["deployment_id"], *automation)


async def _authority(context: CellTargetContext, deadline: float) -> AutomationBinding:
    base = _router_base()
    remaining = min(2.0, deadline - time.monotonic())
    if remaining <= 0:
        raise _refuse("security_unavailable", 503)
    headers = {
        "Authorization": f"Bearer {settings.cell_router_token}",
        "Accept-Encoding": "identity",
    }
    url = f"{base}/cells/v1/cells/{quote(settings.cell, safe='')}/administration"
    async with asyncio.timeout(remaining):
        async with new_client(
            verify=ssl.create_default_context(),
            trust_env=False,
            follow_redirects=False,
            timeout=remaining,
        ) as client:
            async with client.stream("GET", url, headers=headers) as response:
                # A limited or failing router may answer on retry; any other refusal
                # (no automation bot, a stale credential) needs an operator fix.
                if response.status_code == 429 or response.status_code >= 500:
                    raise _refuse("security_unavailable", 503)
                if (
                    response.status_code != 200
                    or response.headers.get("content-encoding", "identity").lower() != "identity"
                ):
                    raise _refuse("automation_unprovisioned", 409)
                data = bytearray()
                async for chunk in response.aiter_raw():
                    if len(data) + len(chunk) > 8192:
                        raise ValueError("Automation metadata is oversized")
                    data.extend(chunk)
        return _binding(bytes(data), context)


def _public_thumbprint(raw: Any) -> str:
    if not isinstance(raw, str):
        raise _refuse("automation_key_changed")
    parsed = decode_json(raw)
    if not isinstance(parsed, dict) or set(parsed) != {"keys"}:
        raise _refuse("automation_key_changed")
    keys = parsed["keys"]
    if not isinstance(keys, list) or len(keys) != 1 or not isinstance(keys[0], dict):
        raise _refuse("automation_key_changed")
    if set(keys[0]) - {"kty", "crv", "x", "y", "n", "e", "alg", "use", "kid"}:
        raise _refuse("automation_key_changed")
    key = jwt.PyJWKSet.from_json(raw).keys[0]
    public = key.key.public_bytes(Encoding.PEM, PublicFormat.SubjectPublicKeyInfo)
    canonical = decode_json(machines.public_jwks(public))["keys"][0]
    if keys[0] != canonical:
        raise _refuse("automation_key_changed")
    return str(canonical["kid"])


def _registered(machine: machines.Machine | None, name: str, auth: AuthInfo) -> str:
    """The thumbprint of an active platform-admin bot of the caller's org that holds
    one key and nothing else: no namespace roles, no workload issuer."""
    if machine is None or (
        machine["name"] != name
        or machine["org"] != auth.org
        or not machine["platform_admin"]
        or machine["claims"]
        or machine["ns_roles"]
        or any(machine[field] for field in ("issuer", "audience", "agent_claim", "jwks_uri"))
        or not machines.MIN_TOKEN_TTL <= machine["max_access_token_s"] <= machines.MAX_TOKEN_TTL
    ):
        raise _refuse("automation_required")
    return _public_thumbprint(machine["public_keys"])


async def verify_registered_bot(auth: AuthInfo | None) -> RegisteredBot:
    """Prove only the caller's live sole-key registration, without assigning a purpose."""
    auth = _principal(auth)
    set_query_tag("cell.admin.security")
    _security_fresh(auth)
    identity = _live_cell()
    name = auth.subject[3:]
    try:
        thumbprint = _registered(await machines.get(name), name, auth)
        subjects = [auth.subject, auth.token_id]
        # A cell admin bot is no person an org's own SCIM token provisions.
        revoked = await revocation.subjects_revoked(
            subjects, issued_at=cast(int, auth.issued_at), org=""
        )
        if revoked or any([await revocation.revoked_outright(subject) for subject in subjects]):
            raise _refuse("automation_revoked")
    except (
        UnicodeError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        jwt.PyJWTError,
        TimeoutError,
    ):
        raise _refuse("security_unavailable", 503) from None
    _security_fresh(auth)
    if _live_cell() != identity:
        raise _refuse("cell_identity_changed")
    return RegisteredBot(auth, *identity, name, thumbprint)


async def registered_bot_identity(auth: AuthInfo | None) -> dict[str, Any]:
    """The caller's public proof; it grants no automation or recovery purpose."""
    bot = await verify_registered_bot(auth)
    answer = {
        "version": 1,
        "cell": bot.cell,
        "deployment_id": bot.deployment_id,
        "name": bot.name,
        "org": bot.auth.org,
        "thumbprint": bot.thumbprint,
        "active": True,
        "platform_admin": True,
    }
    if len(json.dumps(answer, allow_nan=False).encode()) > 2048:
        raise _refuse("security_unavailable", 503)
    return answer


async def verify_automation(
    auth: AuthInfo, context: CellTargetContext, *, deadline: float
) -> VerifiedCellAdmin:
    """Freshly bind this request to accepted cell metadata and its sole bot key."""
    set_query_tag("cell.admin.security")
    auth = _principal(auth)
    _security_fresh(auth)
    _accepted(context)
    try:
        binding = await _authority(context, deadline)
    except (UnicodeError, ValueError, httpx.HTTPError, TimeoutError):
        raise _refuse("security_unavailable", 503) from None
    bot = await verify_registered_bot(auth)
    if bot.name != binding.name or bot.thumbprint != binding.thumbprint:
        raise _refuse("automation_identity_changed")
    _accepted(context)
    return VerifiedCellAdmin(auth, binding)
