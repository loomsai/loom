"""Verify access to every chosen identity without importing its content."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

from server.core.diagnostics import private_work
from server.knowledge.app.mcp_worker_read import WorkerReadRefused, WorkerReadScope
from server.knowledge.domain import mcp_worker_setup as setup
from server.knowledge.domain.mcp_identity import ResourceIdentity, selection_sha256
from server.knowledge.domain.mcp_worker_setup import (
    VerifiedSelectionGrant,
    WorkerSetupRejected,
    checked_worker_selection,
)
from server.knowledge.domain.mcp_worker_source import ReaderConnection, WorkerMode

if TYPE_CHECKING:
    from server.knowledge.app.mcp_worker_read import ProofCheck, WorkerReadChannel


@dataclass(frozen=True, repr=False)
class SelectionAuthority:
    org: str
    namespace: str
    destination_id: UUID
    source_id: UUID
    selection_generation: int
    approval_generation: int
    connection: ReaderConnection

    def scope(self, item: ResourceIdentity) -> WorkerReadScope:
        account = self.connection
        return WorkerReadScope(
            worker_id=account.worker_id,
            org=self.org,
            namespace=self.namespace,
            source_id=self.source_id,
            selection_generation=self.selection_generation,
            requester=account.owner,
            connection_id=account.connection_id,
            connection_generation=account.connection_generation,
            profile_digest=account.profile_digest,
            approval_generation=self.approval_generation,
            resource_id=item.id,
            # Setup proves the owner's own access, so the reader is the source owner.
            source_owner=account,
        )


async def verify_worker_selection(
    authority: SelectionAuthority,
    items: tuple[ResourceIdentity, ...],
    *,
    mode: WorkerMode,
    channel: WorkerReadChannel,
    current: Callable[[], Awaitable[SelectionAuthority | None]],
) -> VerifiedSelectionGrant:
    """Check every identity within the proof's deadline; the grant is as old as its
    oldest check and expires when that check's evidence leaves the age bound."""
    try:
        items = checked_worker_selection(items, mode)
    except WorkerSetupRejected:
        raise WorkerReadRefused("denied") from None
    with private_work():
        # Refused `overloaded` before any check while another proof holds the reservation.
        async with channel.selection_proof() as check:
            try:
                async with asyncio.timeout(setup.proof_seconds(len(items))):
                    oldest = await _check_all(authority, items, check, current)
            except TimeoutError:
                raise WorkerReadRefused("timeout") from None
    return VerifiedSelectionGrant(
        authority.org,
        authority.connection,
        authority.approval_generation,
        selection_sha256(items),
        oldest,
        oldest + setup.MAX_SELECTION_GRANT_AGE_SECONDS,
        authority.namespace,
        authority.destination_id,
        authority.source_id,
        authority.selection_generation,
    )


async def _check_all(
    expected: SelectionAuthority,
    items: tuple[ResourceIdentity, ...],
    check: ProofCheck,
    current: Callable[[], Awaitable[SelectionAuthority | None]],
) -> int:
    """Each check rechecks authority before its request and after its reply, and is
    stamped with Loom's clock before its request; the oldest stamp is returned."""
    stamps: list[int] = []

    async def verify(item: ResourceIdentity) -> None:
        scope = expected.scope(item)

        async def require_current() -> WorkerReadScope:
            if await current() != expected:
                raise WorkerReadRefused("denied")
            return scope

        # Stamped before the request, so the evidence's age counts from the earliest
        # moment the worker's answer can describe.
        stamps.append(int(time.time()))
        async with asyncio.timeout(setup.SELECTION_CHECK_SECONDS):
            await check(scope, require_current=require_current)

    parallelism = setup.SELECTION_PARALLELISM
    for start in range(0, len(items), parallelism):
        pending = [asyncio.create_task(verify(item)) for item in items[start : start + parallelism]]
        try:
            await asyncio.gather(*pending)
        finally:
            for task in pending:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
    if await current() != expected:
        raise WorkerReadRefused("denied")
    return min(stamps)
