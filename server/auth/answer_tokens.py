"""Identify bounded assistant credentials, including their delegated descendants."""

from __future__ import annotations

from typing import TYPE_CHECKING

import jwt

from server.observability.consumer import ASSISTANT_CONSUMER

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo


ANSWER_JTI_PREFIX = "assistant-answer-"


def is_answer_token(auth: AuthInfo) -> bool:
    return (
        auth.consumer == ASSISTANT_CONSUMER
        or auth.token_id.startswith(ANSWER_JTI_PREFIX)
        or any(parent.startswith(ANSWER_JTI_PREFIX) for parent in auth.parents)
    )


def claims_answer_token(token: str) -> bool:
    """Whether a bearer, read without verifying it, says it is an answer token or one
    delegated from one. Open-mode MCP refuses such a bearer when it fails verification
    rather than serving the call with no token, which would drop the answer's
    one-namespace viewer scope (`server.transport.mcp`). Unverified claims can only add
    refusals here, never admit anything."""
    try:
        claims = jwt.decode(token, options={"verify_signature": False})
    except jwt.PyJWTError:
        return False
    jti, parents = claims.get("jti"), claims.get("parents")
    return (
        claims.get("consumer") == ASSISTANT_CONSUMER
        or (isinstance(jti, str) and jti.startswith(ANSWER_JTI_PREFIX))
        or (
            isinstance(parents, list)
            and any(isinstance(p, str) and p.startswith(ANSWER_JTI_PREFIX) for p in parents)
        )
    )
