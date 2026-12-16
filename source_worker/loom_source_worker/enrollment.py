"""Attest a connection to Loom without exposing its credential, and verify the grants
of the enrollment family: an enrollment, and the start, finish and revocation of a
person's own authorization."""

from __future__ import annotations

import asyncio
import hashlib
import json
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from typing import Annotated, Literal, NamedTuple, Protocol
from uuid import UUID

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from pydantic import AfterValidator, StringConstraints

from ._syntax import visible_ascii
from .protocol import (
    ISSUER_CLOCK_LEAD_SECONDS,
    MAX_GRANT_SECONDS,
    ConnectionBinding,
    Digest,
    Generation,
    Principal,
    ReadGrantRefused,
    Wire,
    worker_audience,
)
from .read_service import ReadFailure

# Loom sends a grant of at most 8192 characters.
MAX_ENROLLMENT_TOKEN_BYTES = 8192
# Enrollment is a rare setup step; its slots are separate from read slots.
ENROLLMENT_CONCURRENT = 4
_REALM_DOMAIN = b"loom-source-worker-realm-v1\0"


class EnrollmentBinding(Wire):
    org: Principal
    requester: Principal
    worker_id: UUID
    profile_digest: Digest
    nonce: UUID
    connection_id: UUID
    generation: Generation

    def connection(self) -> ConnectionBinding:
        return ConnectionBinding(
            worker_id=self.worker_id,
            org=self.org,
            owner=self.requester,
            connection_id=self.connection_id,
            generation=self.generation,
            profile_digest=self.profile_digest,
        )


class _Claims(Wire):
    """What every grant of the enrollment family carries."""

    iss: Principal
    aud: str
    iat: int
    exp: int
    binding: EnrollmentBinding


class _GrantClaims(_Claims):
    operation: Literal["enroll"]


def _state(value: str) -> str:
    if not visible_ascii(value, 512):
        raise ValueError("invalid state")
    return value


class _StartClaims(_Claims):
    operation: Literal["authorize_start"]
    state: Annotated[str, AfterValidator(_state)]


class _FinishClaims(_Claims):
    operation: Literal["authorize_finish"]
    code: Annotated[str, StringConstraints(min_length=1, max_length=2048, pattern=r"^[ -~]+$")]
    key_id: Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{16}$")]


class _RevokeClaims(_Claims):
    operation: Literal["authorize_revoke"]


class EnrollmentGrant(NamedTuple):
    """A verified grant's binding, with its issue time and expiry as Loom stamped them."""

    binding: EnrollmentBinding
    issued_at: int
    expires_at: int


AuthorizationOperation = Literal["authorize_start", "authorize_finish", "authorize_revoke"]


@dataclass(frozen=True, repr=False)
class AuthorizationGrant:
    """A verified grant that starts, finishes or revokes a person's authorization. It
    has no repr: a finish grant holds the code."""

    binding: EnrollmentBinding
    expires_at: int
    # Of a start grant: Loom's state, sent to the authorization server as it is.
    state: str = ""
    # Of a finish grant: the code, and the id of the state key the start answered.
    code: str = ""
    key_id: str = ""


class EnrollmentBackend(Protocol):
    async def enrollment(
        self, org: str, profile_digest: str, connection_id: UUID
    ) -> tuple[ConnectionBinding, str | None]: ...


def resource_space(connection: ConnectionBinding, realm: str) -> str:
    """The digest Loom stores for a record's realm, never the realm itself. Equal realms
    match only within one organization and profile. The profile digest and the realm
    hold no NUL, so the fields split one way."""
    fields = "\0".join((connection.org, connection.profile_digest, realm))
    return hashlib.sha256(_REALM_DOMAIN + fields.encode()).hexdigest()


def enrollment_audience(worker_id: UUID) -> str:
    return f"{worker_audience(worker_id)}:enrollment"


def _verified[Claims: _Claims](
    token: str, model: type[Claims], *, issuer: str, worker_id: UUID, key: Ed25519PublicKey
) -> Claims:
    """The claims of one grant of the enrollment family: exactly the model's, signed by
    the pinned issuer for this worker's enrollment audience and alive at most
    `MAX_GRANT_SECONDS`. A grant of another operation of the family has other claims and
    is refused."""
    if not token or not token.isascii() or len(token) > MAX_ENROLLMENT_TOKEN_BYTES:
        raise ReadGrantRefused("invalid enrollment grant")
    try:
        payload = jwt.decode(
            token,
            key,
            algorithms=["EdDSA"],
            issuer=issuer,
            audience=enrollment_audience(worker_id),
            options={
                "require": list(model.model_fields),
                "strict_aud": True,
                "verify_iat": False,
            },
        )
        claims = model.model_validate_json(json.dumps(payload))
        binding = claims.binding
        if (
            not 1 <= claims.exp - claims.iat <= MAX_GRANT_SECONDS
            or claims.iat > time.time() + ISSUER_CLOCK_LEAD_SECONDS
            or binding.worker_id != worker_id
            or binding.requester == "-"
            or binding.nonce.int == 0
            or binding.connection_id.int == 0
        ):
            raise ReadGrantRefused("invalid enrollment grant")
    except (jwt.PyJWTError, ValueError, OverflowError, TypeError, RecursionError):
        raise ReadGrantRefused("invalid enrollment grant") from None
    return claims


def verify_enrollment_grant(
    token: str, *, issuer: str, worker_id: UUID, key: Ed25519PublicKey
) -> EnrollmentGrant:
    claims = _verified(token, _GrantClaims, issuer=issuer, worker_id=worker_id, key=key)
    return EnrollmentGrant(claims.binding, claims.iat, claims.exp)


def verify_authorization_grant(
    token: str,
    operation: AuthorizationOperation,
    *,
    issuer: str,
    worker_id: UUID,
    key: Ed25519PublicKey,
) -> AuthorizationGrant:
    """A grant for `operation` alone, which starts, finishes or revokes a person's
    authorization. A start and a finish name a new connection, so their generation is 1;
    a revocation names the generation Loom stores for the account."""
    if operation == "authorize_revoke":
        revoke = _verified(token, _RevokeClaims, issuer=issuer, worker_id=worker_id, key=key)
        return AuthorizationGrant(revoke.binding, revoke.exp)
    if operation == "authorize_start":
        start = _verified(token, _StartClaims, issuer=issuer, worker_id=worker_id, key=key)
        grant = AuthorizationGrant(start.binding, start.exp, state=start.state)
    else:
        finish = _verified(token, _FinishClaims, issuer=issuer, worker_id=worker_id, key=key)
        grant = AuthorizationGrant(
            finish.binding, finish.exp, code=finish.code, key_id=finish.key_id
        )
    if grant.binding.generation != 1:
        raise ReadGrantRefused("invalid enrollment grant")
    return grant


class EnrollmentService:
    """Sign a statement that the grant's connection is the current credential record.

    The statement echoes the grant's binding and times, with the digest of the record's
    resource realm when it declares one; it never carries the credential, the realm, the
    upstream endpoint or any document data. Startup refuses an enrollment key that is
    the grant key.
    """

    def __init__(
        self,
        *,
        worker_id: UUID,
        issuer: str,
        verifier: Ed25519PublicKey,
        signer: Ed25519PrivateKey,
        backend: EnrollmentBackend,
    ) -> None:
        self._worker_id = worker_id
        self._issuer = issuer
        self._verifier = verifier
        self._signer = signer
        self._backend = backend
        self._active = 0

    @asynccontextmanager
    async def admitted(self, token: str) -> AsyncIterator[EnrollmentGrant]:
        """Verify the grant, then hold one enrollment slot until the caller is done."""
        try:
            grant = verify_enrollment_grant(
                token, issuer=self._issuer, worker_id=self._worker_id, key=self._verifier
            )
        except ReadGrantRefused:
            raise ReadFailure("denied") from None
        with self.slot():
            yield grant

    @contextmanager
    def slot(self) -> Iterator[None]:
        """Hold one enrollment slot. A person's authorization, the same rare setup step,
        takes its slots here too."""
        if self._active >= ENROLLMENT_CONCURRENT:
            raise ReadFailure("overloaded")
        self._active += 1
        try:
            yield
        finally:
            self._active -= 1

    async def statement(self, grant: EnrollmentGrant) -> str:
        binding, issued_at, expires_at = grant
        try:
            async with asyncio.timeout(expires_at - time.time()):
                current, realm = await self._backend.enrollment(
                    binding.org, binding.profile_digest, binding.connection_id
                )
        except TimeoutError:
            raise ReadFailure("timeout") from None
        if current != binding.connection():
            raise ReadFailure("denied")
        attested = binding.model_dump(mode="json")
        if realm is not None:
            attested["resource_space"] = resource_space(current, realm)
        # Loom accepts a statement issued within its challenge window and before its own
        # clock: the grant's times are both, whatever this worker's clock reads. The
        # bounded binding keeps the statement well under Loom's 8192-character limit.
        return jwt.encode(
            {
                "iss": worker_audience(self._worker_id),
                "aud": enrollment_audience(self._worker_id),
                "iat": issued_at,
                "exp": expires_at,
                "binding": attested,
            },
            self._signer,
            algorithm="EdDSA",
        )
