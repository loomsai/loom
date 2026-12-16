"""Verify an approved host's credential-free account enrollment statement."""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated, Literal
from uuid import UUID

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from server.core.diagnostics import private_work
from server.knowledge.app.mcp_worker_authority import CurrentConnection
from server.knowledge.app.mcp_worker_read import AuthorizationOperation, WorkerReadRefused
from server.knowledge.domain.mcp_worker_source import ReaderConnection

_Identity = Annotated[str, StringConstraints(min_length=1, max_length=255)]
_Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
_Counter = Annotated[int, Field(ge=1, le=2**63 - 1)]


# `denied` covers every refusal; `overloaded` and `timeout` may be retried as they are.
type EnrollmentFailure = Literal["denied", "overloaded", "timeout", "unavailable"]
# The worker read failures an enrollment answers as they are; any other is `denied`.
_WORKER_FAILURES: dict[str, EnrollmentFailure] = {
    "overloaded": "overloaded",
    "timeout": "timeout",
    "unavailable": "unavailable",
}


# not a setting: the worker refuses a grant of this family that lives longer
_AUTHORIZATION_GRANT_SECONDS = 30


class EnrollmentRefused(ValueError):
    def __init__(self, reason: EnrollmentFailure = "denied") -> None:
        super().__init__("source connection enrollment unavailable")
        self.reason: EnrollmentFailure = reason


@dataclass(frozen=True, repr=False)
class EnrollmentChallenge:
    """Resolved from Loom's authenticated account and current worker approval."""

    org: str
    requester: str
    worker_id: UUID
    profile_digest: str
    nonce: UUID
    issued_at: int
    expires_at: int
    audience: str
    connection_id: UUID
    connection_generation: int


class _Binding(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    org: _Identity = Field(strict=True)
    requester: _Identity = Field(strict=True)
    worker_id: UUID
    profile_digest: _Digest = Field(strict=True)
    nonce: UUID
    connection_id: UUID
    generation: _Counter = Field(strict=True)
    resource_space: _Digest | None = Field(default=None, strict=True)


def issue_enrollment_grant(
    challenge: EnrollmentChallenge, *, issuer: str, key: Ed25519PrivateKey
) -> str:
    """The caller holds current approval for the challenge's authenticated owner."""
    now = int(time.time())
    # The challenge's fields are fixed where it is issued, and the route bounds `issuer`;
    # only the challenge's window can pass.
    if not challenge.issued_at <= now < challenge.expires_at:
        raise EnrollmentRefused()
    with private_work():
        try:
            binding = _Binding(
                org=challenge.org,
                requester=challenge.requester,
                worker_id=challenge.worker_id,
                profile_digest=challenge.profile_digest,
                nonce=challenge.nonce,
                connection_id=challenge.connection_id,
                generation=challenge.connection_generation,
            )
            return jwt.encode(
                {
                    "iss": issuer,
                    "aud": challenge.audience,
                    "iat": now,
                    "exp": min(challenge.expires_at, now + 30),
                    "operation": "enroll",
                    "binding": binding.model_dump(mode="json", exclude_none=True),
                },
                key,
                algorithm="EdDSA",
            )
        except (ValidationError, jwt.PyJWTError):
            raise EnrollmentRefused() from None


@dataclass(frozen=True, repr=False)
class AuthorizationBinding:
    """The connection a person authorizes or revokes, resolved from Loom's authenticated
    caller. A new connection's generation is 1; a revocation names the generation of the
    account row."""

    org: str
    requester: str
    worker_id: UUID
    profile_digest: str
    nonce: UUID
    connection_id: UUID
    generation: int = 1


def issue_authorization_grant(
    binding: AuthorizationBinding,
    operation: AuthorizationOperation,
    *,
    issuer: str,
    key: Ed25519PrivateKey,
    state: str = "",
    code: str = "",
    key_id: str = "",
) -> str:
    """A grant that starts a person's authorization with Loom's `state`, finishes it
    with the `code` the browser returned and the `key_id` the start answered, or revokes
    it with the family's claims alone. The caller of a start or a finish holds current
    approval for the binding's authenticated owner; the caller of a revocation read the
    binding from the owner's own account row."""
    now = int(time.time())
    own: dict[str, str] = {
        "authorize_start": {"state": state},
        "authorize_finish": {"code": code, "key_id": key_id},
        "authorize_revoke": {},
    }[operation]
    given = {"state": state, "code": code, "key_id": key_id}
    with private_work():
        # A grant carries its operation's claims and no other, and only a revocation
        # names an account that exists, at its stored generation.
        if (
            not all(own.values())
            or any(value for name, value in given.items() if name not in own)
            or (operation != "authorize_revoke" and binding.generation != 1)
        ):
            raise EnrollmentRefused()
        try:
            claims = _Binding(
                org=binding.org,
                requester=binding.requester,
                worker_id=binding.worker_id,
                profile_digest=binding.profile_digest,
                nonce=binding.nonce,
                connection_id=binding.connection_id,
                generation=binding.generation,
            )
            return jwt.encode(
                {
                    "iss": issuer,
                    "aud": f"urn:loom:source-worker:{binding.worker_id}:enrollment",
                    "iat": now,
                    "exp": now + _AUTHORIZATION_GRANT_SECONDS,
                    "operation": operation,
                    "binding": claims.model_dump(mode="json", exclude_none=True),
                    **own,
                },
                key,
                algorithm="EdDSA",
            )
        except (ValidationError, jwt.PyJWTError):
            raise EnrollmentRefused() from None


def verify_enrollment(
    challenge: EnrollmentChallenge, statement: str, *, verifier: Ed25519PublicKey
) -> CurrentConnection:
    """A matching statement attests metadata; the caller consumes the challenge once."""
    with private_work():
        if not statement.isascii() or not 1 <= len(statement) <= 8192:
            raise EnrollmentRefused()
        try:
            claims = jwt.decode(
                statement,
                verifier,
                algorithms=["EdDSA"],
                issuer=f"urn:loom:source-worker:{challenge.worker_id}",
                audience=challenge.audience,
                options={"require": ["iss", "aud", "iat", "exp", "binding"], "strict_aud": True},
            )
            if set(claims) != {"iss", "aud", "iat", "exp", "binding"}:
                raise EnrollmentRefused()
            binding = _Binding.model_validate(claims["binding"])
            issued, expires, now = claims["iat"], claims["exp"], int(time.time())
            if not (
                type(issued) is type(expires) is int
                and challenge.issued_at <= issued <= now < expires <= challenge.expires_at
                and binding.connection_id == challenge.connection_id
                and binding.generation == challenge.connection_generation
                and (
                    binding.org,
                    binding.requester,
                    binding.worker_id,
                    binding.profile_digest,
                    binding.nonce,
                )
                == (
                    challenge.org,
                    challenge.requester,
                    challenge.worker_id,
                    challenge.profile_digest,
                    challenge.nonce,
                )
            ):
                raise EnrollmentRefused()
        except (jwt.PyJWTError, ValidationError, TypeError, RecursionError):
            raise EnrollmentRefused() from None
        return CurrentConnection(
            binding=ReaderConnection(
                binding.requester,
                binding.worker_id,
                binding.connection_id,
                binding.generation,
                binding.profile_digest,
            ),
            active=True,
            resource_space=binding.resource_space,
        )


class _EnrollmentResponse(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)

    statement: Annotated[str, StringConstraints(min_length=1, max_length=8192)] = Field(repr=False)


async def enroll_worker_connection(
    challenge: EnrollmentChallenge,
    *,
    issuer: str,
    key: Ed25519PrivateKey,
    verifier: Ed25519PublicKey,
    require_current: Callable[[], Awaitable[bool]],
    request_statement: Callable[[UUID, str], Awaitable[bytearray]],
    consume: Callable[[CurrentConnection], Awaitable[None]],
) -> CurrentConnection:
    """Consume a verified challenge under durable approval and account locks. The caller
    bounds the whole enrollment with its deadline; the route that supplies `key` and
    `verifier` refuses them equal (`WorkerRoute`)."""
    with private_work():
        try:
            if not await require_current():
                raise EnrollmentRefused()
            grant = issue_enrollment_grant(challenge, issuer=issuer, key=key)
            response = await request_statement(challenge.worker_id, grant)
            # The channel bounds the response (`_MAX_ENROLLMENT_BODY`).
            if not await require_current():
                raise EnrollmentRefused()
            statement = _EnrollmentResponse.model_validate_json(response).statement
            connection = verify_enrollment(challenge, statement, verifier=verifier)
            await consume(connection)
            return connection
        except ValidationError:
            raise EnrollmentRefused() from None
        except WorkerReadRefused as error:
            # Loom's enrollment slots and the worker's 429 are `overloaded`.
            raise EnrollmentRefused(_WORKER_FAILURES.get(error.reason, "denied")) from None
