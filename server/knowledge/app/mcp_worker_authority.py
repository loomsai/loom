"""Resolve a worker read from current Loom authority, before and after I/O."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal
from uuid import UUID

from server.knowledge.app.mcp_worker_read import WorkerReadRefused, WorkerReadScope
from server.knowledge.domain.mcp_worker_source import (
    ReaderConnection,
    WorkerMode,
    WorkerSourceRefused,
    decode_worker_source,
)
from server.knowledge.domain.sources import KnowledgeSource
from server.settings import settings

if TYPE_CHECKING:
    from server.knowledge.domain.mcp_identity import ResourceIdentity
    from server.knowledge.domain.mcp_worker_source import WorkerSourceConfig


@dataclass(frozen=True, repr=False)
class RequestedResource:
    org: str
    namespace: str
    source_name: str
    resource_id: str


@dataclass(frozen=True, repr=False)
class CurrentConnection:
    binding: ReaderConnection
    active: bool
    resource_space: str | None = None


@dataclass(frozen=True, repr=False)
class ReaderStanding:
    subject: str


@dataclass(frozen=True, repr=False)
class ReaderEnrollment:
    selection_generation: int
    connection_id: UUID
    connection_generation: int
    link_generation: int


GetStanding = Callable[[RequestedResource], Awaitable[ReaderStanding | None]]
GetSource = Callable[[str, str, str], Awaitable[KnowledgeSource | None]]
GetWorkerApproval = Callable[[str, str, UUID, str, WorkerMode, bool], Awaitable[int | None]]
# (org, namespace, owner, worker, connection): a collection's own account rows.
GetConnection = Callable[[str, str, str, UUID, UUID], Awaitable[CurrentConnection | None]]
GetEnrollment = Callable[[str, str, UUID, str], Awaitable[ReaderEnrollment | None]]
# The registration's owner still stands: an active directory account, no revocation since
# the registration and a writer grant in its collection.
GetOwnerStanding = Callable[[KnowledgeSource], Awaitable[bool]]


@dataclass(frozen=True, repr=False)
class CurrentRead:
    request: RequestedResource
    standing: GetStanding
    source: GetSource
    connection: GetConnection
    enrollment: GetEnrollment
    worker_approval: GetWorkerApproval
    owner_standing: GetOwnerStanding
    # `live` serves a live registration's live read; `stored` confirms current access to a
    # snapshot or selected-refresh registration's stored copy.
    purpose: Literal["live", "stored"] = "live"

    async def _registration(
        self,
    ) -> tuple[KnowledgeSource, WorkerSourceConfig, tuple[ResourceIdentity, ...], str]:
        requested = self.request
        standing = await self.standing(requested)
        if standing is None or not standing.subject or standing.subject == "-":
            raise WorkerReadRefused("denied")
        source = await self.source(requested.org, requested.namespace, requested.source_name)
        if source is None or (source.org, source.namespace, source.name) != (
            requested.org,
            requested.namespace,
            requested.source_name,
        ):
            raise WorkerReadRefused("denied")
        try:
            config, selected = decode_worker_source(source)
        except WorkerSourceRefused:
            raise WorkerReadRefused("denied") from None
        # A registration serves only the purpose of its mode: live reads for `live`,
        # stored-copy checks for the rest.
        if config.paused or (config.mode == "live") != (self.purpose == "live"):
            raise WorkerReadRefused("denied")
        return source, config, selected, standing.subject

    async def _current_connection(
        self,
        config: WorkerSourceConfig,
        owner: str,
        connection_id: UUID,
        generation: int,
        *,
        refusal: Literal["denied", "reconnect"],
    ) -> CurrentConnection:
        record = await self.connection(
            self.request.org, self.request.namespace, owner, config.worker_id, connection_id
        )
        if (
            record is None
            or not record.active
            or record.binding.connection_generation != generation
            or record.binding.profile_digest != config.profile_digest
        ):
            raise WorkerReadRefused(refusal)
        return record

    async def _team_reader(
        self,
        config: WorkerSourceConfig,
        source_id: UUID,
        requester: str,
    ) -> tuple[CurrentConnection, int]:
        requested = self.request
        enrollment = await self.enrollment(requested.org, requested.namespace, source_id, requester)
        if enrollment is None or enrollment.selection_generation != config.selection_generation:
            raise WorkerReadRefused("denied")
        reader = await self._current_connection(
            config,
            requester,
            enrollment.connection_id,
            enrollment.connection_generation,
            refusal="denied",
        )
        return reader, enrollment.link_generation

    async def _approval_generation(self, config: WorkerSourceConfig, *, team: bool) -> int:
        requested = self.request
        approval = await self.worker_approval(
            requested.org,
            requested.namespace,
            config.worker_id,
            config.profile_digest,
            # `_registration` matched the mode to the purpose.
            config.mode,
            team,
        )
        if approval != config.approval_generation:
            raise WorkerReadRefused("denied")
        return approval

    async def resolve(self) -> WorkerReadScope:
        requested = self.request
        source, config, selected, requester = await self._registration()
        source_id = UUID(source.source_id)
        is_owner = requester == source.owner_subject
        if is_owner:
            if not any(item.id == requested.resource_id for item in selected):
                raise WorkerReadRefused("denied")
            approval = await self._approval_generation(config, team=False)
            owner_account = await self._current_connection(
                config,
                source.owner_subject,
                config.owner_connection_id,
                config.owner_connection_generation,
                refusal="reconnect",
            )
            reader, enrollment_generation = owner_account, 0
        else:
            # Turning team reads off stops every team read at its next check.
            if (
                not settings.knowledge_source_worker_team_reads_enabled
                or config.reader_policy != "current_team_access"
            ):
                raise WorkerReadRefused("denied")
            reader, enrollment_generation = await self._team_reader(config, source_id, requester)
            owner_account = await self._current_connection(
                config,
                source.owner_subject,
                config.owner_connection_id,
                config.owner_connection_generation,
                refusal="denied",
            )
            if not reader.resource_space or reader.resource_space != owner_account.resource_space:
                raise WorkerReadRefused("denied")
            # A team reader reads only while the owner still could: their worker account
            # stays active until erasure, so a deactivated or demoted owner stops it here.
            if not await self.owner_standing(source):
                raise WorkerReadRefused("denied")
            # An approval lookup failure must not reveal whether a team resource was selected.
            approval = await self._approval_generation(config, team=True)
            if not any(item.id == requested.resource_id for item in selected):
                raise WorkerReadRefused("denied")
        return WorkerReadScope(
            worker_id=reader.binding.worker_id,
            org=requested.org,
            namespace=requested.namespace,
            source_id=source_id,
            selection_generation=config.selection_generation,
            requester=requester,
            connection_id=reader.binding.connection_id,
            connection_generation=reader.binding.connection_generation,
            profile_digest=reader.binding.profile_digest,
            approval_generation=approval,
            enrollment_generation=enrollment_generation,
            resource_id=requested.resource_id,
            source_owner=owner_account.binding,
        )
