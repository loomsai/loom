"""The parity replay runs only under tokens it has checked are read-only.

`/v1/whoami` verifies the token and names its roles; a token above viewer anywhere, one the
server does not accept, or an answer that cannot be read refuses the run before any query
is sent. A scoped token's per-namespace roles are read from both the answer and the token.
"""

from __future__ import annotations

import asyncio
from typing import Any, Final

from loom.errors import LoomError, RateLimited
from loom.token import ROLE_RANK, decode_token_claims
from loom.transport import Transport

VIEWER_TOKEN_HINT: Final = "make one with: loom token create --namespace-role <namespace>=viewer"
_VIEWER: Final = ROLE_RANK["viewer"]


class RefusedToken(Exception):
    """A token the replay will not run under, named by its principal label."""

    def __init__(self, label: str, why: str) -> None:
        super().__init__(
            f"parity: the token for principal '{label}' is refused: {why}; {VIEWER_TOKEN_HINT}"
        )
        self.label = label


def _above_viewer(role: object) -> bool:
    """True for a role over viewer, and for any name this SDK does not know."""
    return ROLE_RANK.get(str(role).lower(), _VIEWER + 1) > _VIEWER


def _scoped_roles(label: str, me: dict[str, Any], token: str) -> list[tuple[str, str]]:
    """(namespace, role) of the answer's `ns_roles` and of the token's own claim."""
    answered = me.get("ns_roles") or {}
    if not isinstance(answered, dict):
        raise RefusedToken(label, "/v1/whoami answered ns_roles that is not an object")
    claims = decode_token_claims(token)  # unverified; whoami verified the token
    return [(str(ns), str(r)) for ns, r in answered.items()] + list(
        claims.ns_roles if claims else ()
    )


async def _whoami(t: Transport) -> dict[str, Any]:
    """`/v1/whoami`, sent again after a failure the SDK classes retryable (a 503 while the
    server cannot verify tokens yet, a refused connection) within the transport's retry
    policy: `request` resends only after a 429, and a GET changes nothing. A 429 the
    transport waited out to its budget is not sent again."""
    attempt = 0
    while True:
        attempt += 1
        try:
            return await t.request_json("GET", "/v1/whoami")
        except LoomError as e:
            if attempt >= t.retry.max_attempts or not e.retryable or isinstance(e, RateLimited):
                raise
        await asyncio.sleep(t.retry.backoff_for(attempt))


async def require_read_only(base_url: str, label: str, token: str) -> None:
    """Raise `RefusedToken` unless `/v1/whoami` accepts `token` and every role it holds,
    flat or per namespace, is viewer. `base_url` is one `checked_base_url` accepted."""
    try:
        t = Transport(base_url, token)
    except LoomError as e:  # a token no request can carry; the text holds none of it
        raise RefusedToken(label, str(e)) from e
    try:
        me = await _whoami(t)
    except LoomError as e:  # a 5xx or no answer after the retries, a 429 past its budget
        raise RefusedToken(
            label,
            f"/v1/whoami could not be read ({type(e).__name__}); the replay runs only under "
            "a token it has checked",
        ) from e
    finally:
        await t.close()
    if me.get("authenticated") is not True:
        raise RefusedToken(label, "the server does not accept it (expired, revoked or unsigned)")
    for name in ("roles", "wielded_roles"):
        roles = me.get(name) or []
        if not isinstance(roles, list):
            raise RefusedToken(label, f"/v1/whoami answered {name} that is not a list")
        if held := next((r for r in roles if _above_viewer(r)), None):
            role = str(held).lower()
            raise RefusedToken(label, f"it holds the {role} role; the replay needs a viewer token")
    for ns, role in _scoped_roles(label, me, token):
        if _above_viewer(role):
            raise RefusedToken(
                label,
                f"it holds {role.lower()} on namespace '{ns}'; the replay needs a viewer token",
            )
