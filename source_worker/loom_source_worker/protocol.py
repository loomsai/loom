"""Caller, selection and account bindings for the transient worker read channel."""

from __future__ import annotations

import json
import time
from typing import Annotated, Literal
from uuid import UUID

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    field_validator,
    model_validator,
)

from ._syntax import MAX_CURSOR_BYTES, MAX_METADATA_BYTES, has_cc_control

Principal = Annotated[str, StringConstraints(min_length=1, max_length=255)]
Digest = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]
Generation = Annotated[int, Field(ge=1, le=2**63 - 1)]
_Resource = Annotated[str, StringConstraints(min_length=1)]
_MAX_GRANT_BYTES = 24_576
# Bytes of the query a search grant carries.
MAX_QUERY_BYTES = 4000
MAX_GRANT_SECONDS = 30
# The longest a watch grant asks the worker to keep watching one source.
MAX_LEASE_SECONDS = 3600
# A grant issued by a clock this far ahead is still fresh; expiry has no leeway.
ISSUER_CLOCK_LEAD_SECONDS = 2


class ReadGrantRefused(Exception):
    """The worker cannot authorize this read."""


class Wire(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True, strict=True)


class ReadBinding(Wire):
    worker_id: UUID
    org: Principal
    namespace: Principal
    source_id: UUID
    selection_generation: Generation
    requester: Principal
    connection_id: UUID
    connection_generation: Generation
    profile_digest: Digest
    resource_id: _Resource

    @field_validator("resource_id")
    @classmethod
    def _bound_resource_bytes(cls, value: str) -> str:
        if len(value.encode("utf-8")) > MAX_METADATA_BYTES:
            raise ValueError("resource identity exceeds the byte limit")
        return value


class ReadGrant(Wire):
    version: Literal[1] = 1
    request_id: UUID
    operation: Literal["live", "check_access"]
    binding: ReadBinding


class AccountBinding(Wire):
    """The account a listing, a search or a capability report reads. It names no source,
    selection or resource."""

    worker_id: UUID
    org: Principal
    namespace: Principal
    requester: Principal
    connection_id: UUID
    connection_generation: Generation
    profile_digest: Digest


def _plain(value: str, maximum: int) -> bool:
    return len(value.encode("utf-8")) <= maximum and not has_cc_control(value)


class AccountGrant(Wire):
    """One call on an account. `list` asks the upstream's own listing for a page and
    carries no query; `search` carries the query for the profile's search mapping;
    `capabilities` asks what the server offers and carries no query and no cursor."""

    version: Literal[1] = 1
    request_id: UUID
    operation: Literal["list", "search", "capabilities"]
    binding: AccountBinding
    query: str
    cursor: str | None

    @model_validator(mode="after")
    def _bound_query_and_cursor(self) -> AccountGrant:
        if not _plain(self.query, MAX_QUERY_BYTES) or (self.operation == "search") != bool(
            self.query
        ):
            raise ValueError("invalid query")
        if self.cursor is not None and not (
            self.operation != "capabilities"
            and self.cursor
            and _plain(self.cursor, MAX_CURSOR_BYTES)
        ):
            raise ValueError("invalid cursor")
        return self


class WatchGrant(Wire):
    """One call that names the resources of one source to watch. `source_id` and
    `selection_generation` are keys Loom chose: the worker cannot check them and only
    keeps what it remembers apart by them. `lease_seconds` is how long the worker keeps
    watching for the source, not the grant's life. `ids_sha256` is the SHA-256 of the
    request body's bytes."""

    version: Literal[1] = 1
    request_id: UUID
    operation: Literal["watch"]
    binding: AccountBinding
    source_id: UUID
    selection_generation: Generation
    lease_seconds: Annotated[int, Field(ge=1, le=MAX_LEASE_SECONDS)]
    ids_sha256: Digest


Offered = Literal["supported", "unsupported"]


class CapabilityReport(Wire):
    """What the server behind one account offers, a closed word a key. No server proves
    that a resource is gone or says who may see a document, and no listing promises to
    be everything, so those three keys never hold `supported`."""

    listing: Offered
    search: Offered
    revisions: Offered
    removal_evidence: Literal["unsupported"] = "unsupported"
    subscriptions: Offered
    list_changes: Offered
    complete_enumeration: Literal["unknown", "unsupported"]
    document_permissions: Literal["unsupported"] = "unsupported"

    @model_validator(mode="after")
    def _enumeration_follows_listing(self) -> CapabilityReport:
        if (self.complete_enumeration == "unknown") != (self.listing == "supported"):
            raise ValueError("invalid complete_enumeration")
        return self


class _Claims(Wire):
    iss: Principal
    aud: str
    iat: int
    exp: int


class _GrantClaims(_Claims):
    grant: ReadGrant


class _AccountClaims(_Claims):
    grant: AccountGrant


class _WatchClaims(_Claims):
    grant: WatchGrant


_Grant = ReadGrant | AccountGrant | WatchGrant


class ConnectionBinding(Wire):
    worker_id: UUID
    org: Principal
    owner: Principal
    connection_id: UUID
    generation: Generation
    profile_digest: Digest

    def authorize(self, grant: _Grant) -> None:
        binding = grant.binding
        expected = (
            binding.worker_id,
            binding.org,
            binding.requester,
            binding.connection_id,
            binding.connection_generation,
            binding.profile_digest,
        )
        actual = (
            self.worker_id,
            self.org,
            self.owner,
            self.connection_id,
            self.generation,
            self.profile_digest,
        )
        if actual != expected:
            raise ReadGrantRefused("connection binding refused")


def worker_audience(worker_id: UUID) -> str:
    return f"urn:loom:source-worker:{worker_id}"


def _issue(
    model: type[_GrantClaims] | type[_AccountClaims] | type[_WatchClaims],
    grant: _Grant,
    *,
    issuer: str,
    key: Ed25519PrivateKey,
    lifetime_seconds: int,
) -> str:
    if type(lifetime_seconds) is not int or not 1 <= lifetime_seconds <= MAX_GRANT_SECONDS:
        raise ValueError("invalid grant lifetime")
    issued_at = int(time.time())
    claims = model.model_validate(
        {
            "iss": issuer,
            "aud": worker_audience(grant.binding.worker_id),
            "iat": issued_at,
            "exp": issued_at + lifetime_seconds,
            "grant": grant,
        }
    )
    signed = jwt.encode(claims.model_dump(mode="json"), key, algorithm="EdDSA")
    if len(signed) > _MAX_GRANT_BYTES:
        raise ValueError("grant exceeds the byte limit")
    return signed


def _verify[Claims: (_GrantClaims, _AccountClaims, _WatchClaims)](
    token: str, model: type[Claims], *, issuer: str, worker_id: UUID, key: Ed25519PublicKey
) -> Claims:
    """The claims of one grant: exactly the model's, signed by the pinned issuer for this
    worker and alive at most `MAX_GRANT_SECONDS`. The models forbid unknown keys, so a
    grant of another kind is refused."""
    if not token or not token.isascii() or len(token) > _MAX_GRANT_BYTES:
        raise ReadGrantRefused("invalid grant")
    try:
        payload = jwt.decode(
            token,
            key,
            algorithms=["EdDSA"],
            issuer=issuer,
            audience=worker_audience(worker_id),
            options={
                "require": ["iss", "aud", "iat", "exp", "grant"],
                "strict_aud": True,
                "verify_iat": False,
            },
        )
        claims = model.model_validate_json(json.dumps(payload))
        if (
            not 1 <= claims.exp - claims.iat <= MAX_GRANT_SECONDS
            or claims.iat > time.time() + ISSUER_CLOCK_LEAD_SECONDS
            or claims.grant.binding.worker_id != worker_id
        ):
            raise ReadGrantRefused("invalid grant")
    except (jwt.PyJWTError, ValueError, OverflowError, TypeError, RecursionError):
        raise ReadGrantRefused("invalid grant") from None
    return claims


def issue_read_grant(
    grant: ReadGrant, *, issuer: str, key: Ed25519PrivateKey, lifetime_seconds: int
) -> str:
    return _issue(_GrantClaims, grant, issuer=issuer, key=key, lifetime_seconds=lifetime_seconds)


def verify_read_grant(
    token: str, *, issuer: str, worker_id: UUID, key: Ed25519PublicKey
) -> tuple[ReadGrant, int]:
    claims = _verify(token, _GrantClaims, issuer=issuer, worker_id=worker_id, key=key)
    return claims.grant, claims.exp


def issue_account_grant(
    grant: AccountGrant, *, issuer: str, key: Ed25519PrivateKey, lifetime_seconds: int
) -> str:
    """A signed listing, search or capabilities grant. A query and cursor whose signed
    form passes the grant's byte bound are refused whole."""
    return _issue(_AccountClaims, grant, issuer=issuer, key=key, lifetime_seconds=lifetime_seconds)


def verify_account_grant(
    token: str, *, issuer: str, worker_id: UUID, key: Ed25519PublicKey
) -> tuple[AccountGrant, int]:
    claims = _verify(token, _AccountClaims, issuer=issuer, worker_id=worker_id, key=key)
    return claims.grant, claims.exp


def issue_watch_grant(
    grant: WatchGrant, *, issuer: str, key: Ed25519PrivateKey, lifetime_seconds: int
) -> str:
    return _issue(_WatchClaims, grant, issuer=issuer, key=key, lifetime_seconds=lifetime_seconds)


def verify_watch_grant(
    token: str, *, issuer: str, worker_id: UUID, key: Ed25519PublicKey
) -> tuple[WatchGrant, int]:
    claims = _verify(token, _WatchClaims, issuer=issuer, worker_id=worker_id, key=key)
    return claims.grant, claims.exp
