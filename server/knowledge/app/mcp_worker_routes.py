"""Own connections to operator-provisioned source workers, never their upstreams."""

from __future__ import annotations

import ssl
from bisect import bisect_right
from contextlib import AsyncExitStack, asynccontextmanager
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import TYPE_CHECKING, NamedTuple

from server.knowledge.app.mcp_worker_enrollment_flow import EnrollmentRoute
from server.knowledge.app.mcp_worker_read import WorkerReadChannel, live_grant_seconds
from server.knowledge.domain.mcp_worker_setup import MAX_WORKER_PROFILE_PAGE
from server.knowledge.domain.mcp_worker_source import WorkerMode
from server.settings import settings

if TYPE_CHECKING:
    from collections.abc import AsyncIterator, Mapping
    from uuid import UUID

    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )

_MAX_PROFILES_PER_WORKER = 4096  # not a setting: bounds profile lookup for one worker
# not a setting: a 4,000,000-byte document at worst-case JSON escaping, plus its envelope
_MAX_WORKER_RESPONSE_BYTES = 25_000_000

type ProfileKey = tuple[UUID, str]


class ProfileFields(NamedTuple):
    """What the operator states a profile's field profile keeps, and redacts as
    `<path>: <form>`."""

    keep: tuple[str, ...]
    redact: tuple[str, ...]


@dataclass(frozen=True, repr=False)
class WorkerProfile:
    org: str
    digest: str
    modes: frozenset[WorkerMode]
    team_access: bool = False
    # A person connects their own account on the profile from a browser.
    person_authorization: bool = False
    # The operator's statement of the profile's field profile; None for none stated.
    fields: ProfileFields | None = None

    # The strict routes model fixes each field's shape; a profile never names every org.
    def __post_init__(self) -> None:
        if self.org == "*":
            raise ValueError("invalid source worker profile")


@dataclass(frozen=True, repr=False)
class WorkerRoute:
    worker_id: UUID
    tls_origin: str
    tls: ssl.SSLContext
    issuer: str
    grant_key: Ed25519PrivateKey
    profiles: tuple[WorkerProfile, ...]
    max_live_requests: int
    # The worker's separate key for its enrollment statements; none disables enrollment.
    enrollment_verifier: Ed25519PublicKey | None = None

    def __post_init__(self) -> None:
        if not (
            self.worker_id.int
            and self.issuer.isascii()
            and 1 <= len(self.issuer) <= 255
            and 0 < len(self.profiles) <= _MAX_PROFILES_PER_WORKER
            and len({(profile.org, profile.digest) for profile in self.profiles})
            == len(self.profiles)
            and (
                self.enrollment_verifier is None
                or self.enrollment_verifier.public_bytes_raw()
                != self.grant_key.public_key().public_bytes_raw()
            )
        ):
            raise ValueError("invalid source worker route")


@dataclass(frozen=True, repr=False)
class _EnrollmentIdentity:
    issuer: str
    request_signer: Ed25519PrivateKey
    statement_verifier: Ed25519PublicKey


@dataclass(frozen=True, repr=False)
class WorkerRoutes:
    _channels: Mapping[UUID, WorkerReadChannel]
    _profiles: Mapping[tuple[UUID, str, str], WorkerProfile]
    _enrollment: Mapping[UUID, _EnrollmentIdentity]
    # Each org's (worker, digest) keys in order, so a profile page is one bisect.
    _ordered: Mapping[str, tuple[ProfileKey, ...]] = field(init=False)

    def __post_init__(self) -> None:
        ordered: dict[str, list[ProfileKey]] = {}
        for worker_id, org, digest in self._profiles:
            ordered.setdefault(org, []).append((worker_id, digest))
        keys = {org: tuple(sorted(found)) for org, found in ordered.items()}
        object.__setattr__(self, "_ordered", MappingProxyType(keys))

    def get(self, worker_id: UUID) -> WorkerReadChannel | None:
        return self._channels.get(worker_id)

    def profile(self, worker_id: UUID, org: str, profile_digest: str) -> WorkerProfile | None:
        return self._profiles.get((worker_id, org, profile_digest))

    def enrolls(self, worker_id: UUID) -> bool:
        """Whether the operator gave this worker an enrollment key."""
        return worker_id in self._enrollment

    def grant_signer(self, worker_id: UUID) -> tuple[str, Ed25519PrivateKey] | None:
        """The issuer and key that sign a grant of the enrollment family for this worker,
        whatever the collection's approval: a revocation needs none."""
        identity = self._enrollment.get(worker_id)
        return None if identity is None else (identity.issuer, identity.request_signer)

    def permits(
        self, worker_id: UUID, org: str, profile_digest: str, mode: WorkerMode, team: bool
    ) -> bool:
        profile = self.profile(worker_id, org, profile_digest)
        return profile is not None and mode in profile.modes and (not team or profile.team_access)

    def provisioned_page(
        self, org: str, *, after: ProfileKey | None, limit: int
    ) -> tuple[tuple[tuple[UUID, WorkerProfile, bool], ...], bool]:
        """One page of the org's provisioned profiles after `after`, each with whether its
        worker enrolls accounts, and whether more follow. Never a route or a key."""
        if type(limit) is not int or not 1 <= limit <= MAX_WORKER_PROFILE_PAGE:
            raise ValueError("invalid source worker profile page size")
        ordered = self._ordered.get(org, ())
        start = bisect_right(ordered, after) if after is not None else 0
        keys = ordered[start : start + limit]
        items = tuple(
            (worker, self._profiles[(worker, org, digest)], self.enrolls(worker))
            for worker, digest in keys
        )
        return items, start + limit < len(ordered)

    def enrollment_route(
        self, worker_id: UUID, org: str, namespace: str, profile_digest: str, generation: int
    ) -> EnrollmentRoute | None:
        """The keys to enroll an account under one current collection approval, or None
        when the operator provisioned no enrollment key or not this profile."""
        identity = self._enrollment.get(worker_id)
        channel = self.get(worker_id)
        if (
            identity is None
            or channel is None
            or self.profile(worker_id, org, profile_digest) is None
            or generation <= 0
        ):
            return None
        return EnrollmentRoute(
            org,
            namespace,
            worker_id,
            profile_digest,
            generation,
            identity.issuer,
            identity.request_signer,
            identity.statement_verifier,
            channel,
        )


@asynccontextmanager
async def open_worker_routes(routes: tuple[WorkerRoute, ...]) -> AsyncIterator[WorkerRoutes]:
    """Create one bounded client pool per configured worker and close them on shutdown."""
    if len({route.worker_id for route in routes}) != len(routes):
        raise ValueError("duplicate source worker id")
    async with AsyncExitStack() as stack:
        channels = {}
        profiles = {}
        enrollment = {}
        for route in routes:
            channel = WorkerReadChannel(
                worker_id=route.worker_id,
                origin=route.tls_origin,
                issuer=route.issuer,
                signing_key=route.grant_key,
                grant_seconds=live_grant_seconds(settings.knowledge_source_worker_live_timeout_s),
                max_response_bytes=_MAX_WORKER_RESPONSE_BYTES,
                max_inflight=route.max_live_requests,
                # Each of the turns running at once sends up to the copy concurrency.
                copy_slots=settings.knowledge_source_worker_copy_concurrency
                * settings.knowledge_source_worker_turn_concurrency,
                tls=route.tls,
            )
            stack.push_async_callback(channel.close)
            channels[route.worker_id] = channel
            for profile in route.profiles:
                profiles[(route.worker_id, profile.org, profile.digest)] = profile
            if route.enrollment_verifier is not None:
                enrollment[route.worker_id] = _EnrollmentIdentity(
                    route.issuer, route.grant_key, route.enrollment_verifier
                )
        yield WorkerRoutes(
            MappingProxyType(channels), MappingProxyType(profiles), MappingProxyType(enrollment)
        )
