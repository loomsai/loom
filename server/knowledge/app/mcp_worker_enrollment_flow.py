"""Link a worker account under current Loom ownership and approval exactly once."""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

from server.core.diagnostics import private_work
from server.knowledge.app.mcp_worker_enrollment import (
    EnrollmentChallenge,
    EnrollmentRefused,
    enroll_worker_connection,
)
from server.knowledge.store import pg_mcp_worker_enrollment as enrollment

log = logging.getLogger(__name__)
# not a setting: how long an issued challenge stays live; the store refuses over 120
CHALLENGE_SECONDS = 30
# A best-effort cleanup past the caller's deadline; an unspent challenge still expires
# after `CHALLENGE_SECONDS`.
_SPEND_SECONDS = 1.0  # not a setting: bounds a cleanup, not a tunable wait

if TYPE_CHECKING:
    from asyncpg import Connection
    from cryptography.hazmat.primitives.asymmetric.ed25519 import (
        Ed25519PrivateKey,
        Ed25519PublicKey,
    )

    from server.knowledge.app.mcp_worker_authority import CurrentConnection
    from server.knowledge.app.mcp_worker_read import WorkerReadChannel


@dataclass(frozen=True, repr=False)
class EnrollmentRoute:
    """The admin's current approval and the deployment's registered channel."""

    approval_org: str
    approval_namespace: str
    worker_id: UUID
    profile_digest: str
    approval_generation: int
    issuer: str
    grant_key: Ed25519PrivateKey
    worker_key: Ed25519PublicKey
    channel: WorkerReadChannel


@dataclass(frozen=True, repr=False)
class EnrollmentAuthority:
    """Server-resolved identity; none originates from submitted wire fields. The account is
    enrolled in the route's approval collection."""

    org: str
    owner: str
    origin: enrollment.WriteOrigin
    route: EnrollmentRoute
    # Obtain the owner's current role and erasure standing in `route.approval_namespace`
    # and that collection's worker approval; the caller that wires this checks no other
    # collection. On writes, use the supplied transaction and its authority fences.
    current_generation: Callable[[Connection | None], Awaitable[int | None]]

    async def is_current(self, conn: Connection | None) -> bool:
        current = await self.current_generation(conn)
        return type(current) is int and current == self.route.approval_generation


async def link_worker_account(
    authority: EnrollmentAuthority, *, connection_id: UUID, generation: int, deadline: float
) -> CurrentConnection:
    with private_work():
        try:
            async with asyncio.timeout_at(deadline):
                return await _link(authority, connection_id=connection_id, generation=generation)
        except TimeoutError:
            raise EnrollmentRefused("timeout") from None


def _challenge(
    authority: EnrollmentAuthority, connection_id: UUID, generation: int
) -> tuple[enrollment.Challenge, EnrollmentChallenge]:
    route = authority.route
    if (
        authority.org != route.approval_org
        or not route.approval_namespace
        or not authority.owner
        or authority.owner == "-"
        or connection_id.int == 0
        or type(generation) is not int
        or not 0 < generation < 2**63
    ):
        raise EnrollmentRefused()
    # A live read finds an account only in the source's collection, so the account is
    # enrolled in the collection whose approval this checks.
    account = enrollment.AccountKey(
        authority.org,
        route.approval_namespace,
        authority.owner,
        route.worker_id,
        route.profile_digest,
        connection_id,
    )
    now = int(time.time())
    challenge = enrollment.Challenge(account, generation, uuid4(), now, now + CHALLENGE_SECONDS)
    wire = EnrollmentChallenge(
        org=account.org,
        requester=account.requester,
        worker_id=account.worker_id,
        profile_digest=account.profile_digest,
        nonce=challenge.nonce,
        issued_at=challenge.issued_at,
        expires_at=challenge.expires_at,
        audience=f"urn:loom:source-worker:{account.worker_id}:enrollment",
        connection_id=account.connection_id,
        connection_generation=challenge.generation,
    )

    return challenge, wire


async def _link(
    authority: EnrollmentAuthority, *, connection_id: UUID, generation: int
) -> CurrentConnection:
    route = authority.route
    challenge, wire = _challenge(authority, connection_id, generation)
    account = challenge.account

    async def current() -> bool:
        return await authority.is_current(None)

    async def consume(proposed: CurrentConnection) -> None:
        # `verify_enrollment` matched the statement to `wire`. A refusal raises inside the
        # transaction, so it rolls back; `_link` then spends the challenge in its own.
        async with enrollment.owner_transaction(account) as conn:
            if not await authority.is_current(conn) or not await enrollment.consume_challenge(
                conn, challenge, resource_space=proposed.resource_space
            ):
                raise EnrollmentRefused()

    # Set before the issue commits, so a cancellation at the commit is still spent.
    issued = False
    try:
        async with enrollment.owner_transaction(account) as conn:
            if not await authority.is_current(conn):
                raise EnrollmentRefused()
            if not await enrollment.issue_challenge(conn, challenge, authority.origin):
                # The owner's own enrollment of this account is still in flight. A live
                # challenge of anyone else's for the connection ID is refused as any
                # other refusal is, so it says nothing about their accounts.
                busy = await enrollment.challenge_live(conn, account)
                raise EnrollmentRefused("overloaded" if busy else "denied")
            issued = True
        return await enroll_worker_connection(
            wire,
            issuer=route.issuer,
            key=route.grant_key,
            verifier=route.worker_key,
            require_current=current,
            request_statement=route.channel.request_enrollment,
            consume=consume,
        )
    except BaseException:
        # An issued challenge left live would refuse the owner's retry until it expired.
        if issued:
            await _spend(challenge)
        raise


async def _spend(challenge: enrollment.Challenge) -> None:
    try:
        async with asyncio.timeout(_SPEND_SECONDS):
            async with enrollment.owner_transaction(challenge.account) as conn:
                await enrollment.spend_challenge(conn, challenge)
    except Exception as e:  # noqa: BLE001 — a failed spend must not replace the enrollment's error
        log.warning("source worker enrollment challenge not spent: %s", type(e).__name__)
