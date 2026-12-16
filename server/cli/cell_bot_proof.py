"""Prove two explicit bot keys before an operator provisions their public purposes."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from server.cli import cell_each_http as transport
from server.cli import cell_each_state as history
from server.core import cell_identity

if TYPE_CHECKING:
    import ssl

    import httpx


@dataclass(frozen=True)
class BotKey:
    name: str
    thumbprint: str
    key_file: Path


def _refuse() -> ValueError:
    return ValueError("Bot provisioning proof refused")


@dataclass(frozen=True)
class Inputs:
    """The cell's identity and origin, both bots, their private keys and the TLS trust,
    read and checked locally."""

    cell: str
    deployment_id: str
    origin: str
    automation: BotKey
    recovery: BotKey
    pems: tuple[bytes, bytes] = field(repr=False)  # private keys stay out of any repr
    tls: ssl.SSLContext


def read_inputs(
    cell: str,
    deployment_id: str,
    host: str,
    automation: BotKey,
    recovery: BotKey,
    ca_file: Path | None,
) -> Inputs:
    """Check the arguments, read both key files and the CA bundle, and refuse a key that
    does not derive its given thumbprint; no network access."""
    if not cell_identity.is_cell_name(cell) or not cell_identity.is_identity(deployment_id):
        raise _refuse()
    origin = transport.checked_origin("https://" + host)
    for bot in (automation, recovery):
        if not cell_identity.is_identity(bot.name) or not cell_identity.is_thumbprint(
            bot.thumbprint
        ):
            raise _refuse()
    if automation.name == recovery.name or automation.thumbprint == recovery.thumbprint:
        raise _refuse()
    pems = []
    for bot in (automation, recovery):
        pem = history.read_private(bot.key_file, 65536)
        transport.bot_signing_key(pem, bot.thumbprint)
        pems.append(pem)
    tls = transport.tls_context({"ca_file": ca_file} if ca_file is not None else {})
    return Inputs(cell, deployment_id, origin, automation, recovery, (pems[0], pems[1]), tls)


# A newer server may add whoami fields; only these are proved.
_WHOAMI_KEYS = frozenset(
    {
        "authenticated",
        "subject",
        "org",
        "namespaces",
        "roles",
        "is_service_account",
        "kid",
        "exp",
        "iat",
    }
)


def _whoami(answer: dict[str, Any], name: str) -> str:
    if not _WHOAMI_KEYS <= answer.keys():
        raise _refuse()
    expires, issued = answer["exp"], answer["iat"]
    # The token is judged by its own lifetime, not by this machine's wall clock.
    if (
        answer["authenticated"] is not True
        or answer["is_service_account"] is not True
        or answer["subject"] != "sa:" + name
        or answer["namespaces"] != ["*"]
        or answer["roles"] != ["PLATFORM_ADMIN"]
        or not cell_identity.is_text(answer["org"], 256)
        or not cell_identity.is_text(answer["kid"], 256)
        or type(expires) is not int
        or type(issued) is not int
        or not transport.DISPATCH_NEEDS_S <= expires - issued <= transport.TOKEN_LIFETIME_S
    ):
        raise _refuse()
    org: str = answer["org"]
    return org


def _registration(
    answer: dict[str, Any], cell: str, deployment_id: str, bot: BotKey, org: str
) -> None:
    if not {
        "version",
        "cell",
        "deployment_id",
        "name",
        "org",
        "thumbprint",
        "active",
        "platform_admin",
    } <= answer.keys() or not transport.known_version(answer["version"]):
        raise _refuse()
    expected = (cell, deployment_id, bot.name, org, bot.thumbprint)
    actual = tuple(answer[key] for key in ("cell", "deployment_id", "name", "org", "thumbprint"))
    if actual != expected or answer["active"] is not True or answer["platform_admin"] is not True:
        raise _refuse()


async def _one(
    client: httpx.AsyncClient,
    origin: str,
    cell: str,
    deployment_id: str,
    bot: BotKey,
    pem: bytes,
    deadline: float,
) -> None:
    endpoint = origin + "/oauth/token"
    assertion = transport.bot_assertion(
        pem, name=bot.name, thumbprint=bot.thumbprint, endpoint=endpoint
    )
    issued = time.monotonic()
    status, answer = await transport.request_json(
        client,
        "POST",
        endpoint,
        limit=16384,
        deadline=deadline,
        form={
            "grant_type": "client_credentials",
            "client_id": bot.name,
            "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer",
            "client_assertion": assertion,
            "expires_in": str(transport.TOKEN_LIFETIME_S),
        },
    )
    if status != 200:
        raise _refuse()
    token, _expires = transport.bot_access(answer, bot.name, issued)
    status, answer = await transport.request_json(
        client, "GET", origin + "/v1/whoami", bearer=token, limit=2048, deadline=deadline
    )
    if status != 200:
        raise _refuse()
    org = _whoami(answer, bot.name)
    status, answer = await transport.request_json(
        client,
        "POST",
        origin + "/v1/admin/cell.bot_identity",
        bearer=token,
        body={},
        limit=2048,
        deadline=deadline,
    )
    if status != 200:
        raise _refuse()
    _registration(answer, cell, deployment_id, bot, org)


async def prove_pair(inputs: Inputs) -> list[dict[str, str]]:
    """Return public records after two live proofs; perform no metadata write or action."""
    import httpx

    cell, deployment_id, origin = inputs.cell, inputs.deployment_id, inputs.origin
    deadline = time.monotonic() + 30.0
    async with asyncio.timeout_at(deadline):
        async with httpx.AsyncClient(
            verify=inputs.tls, follow_redirects=False, trust_env=False, timeout=15.0
        ) as client:
            status, metadata = await transport.request_json(
                client,
                "GET",
                origin + "/.well-known/oauth-authorization-server",
                limit=16384,
                deadline=deadline,
            )
            if (
                status != 200
                or metadata.get("token_endpoint") != origin + "/oauth/token"
                or (metadata.get("issuer", origin) != origin)
            ):
                raise _refuse()
            # Both purposes require their own key proof, never a fallback for an action.
            automation_pem, recovery_pem = inputs.pems
            await _one(
                client, origin, cell, deployment_id, inputs.automation, automation_pem, deadline
            )
            await _one(client, origin, cell, deployment_id, inputs.recovery, recovery_pem, deadline)
    return [
        {"purpose": purpose, "name": bot.name, "thumbprint": bot.thumbprint}
        for purpose, bot in (("automation", inputs.automation), ("recovery", inputs.recovery))
    ]
