"""Apply the Loom collection and session publication gates to a live source read."""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from server.auth import authz
from server.auth.answer_tokens import is_answer_token
from server.auth.context import current_auth
from server.auth.jwt import AuthInfo
from server.auth.session_protection import protected_for
from server.core import request_tail, request_work
from server.core.ch import query_tag, sequential_reads
from server.core.diagnostics import private_work
from server.core.errors import AuthInsufficientError, ValidationError
from server.identity.domain.read_scope import effective_read_scope
from server.knowledge.api.models_source_live import KnowledgeSourceLiveDocument
from server.knowledge.app import connected_accounts, session_admission
from server.knowledge.app.mcp_worker_authority import (
    CurrentRead,
    GetConnection,
    GetEnrollment,
    GetOwnerStanding,
    GetSource,
    GetWorkerApproval,
    ReaderStanding,
    RequestedResource,
)
from server.knowledge.app.mcp_worker_live import ResolveWorker, read_selected_live
from server.knowledge.app.mcp_worker_read import WorkerReadRefused, WorkerReadScope
from server.knowledge.domain.sources import KnowledgeSource
from server.operations.base import Role
from server.settings import settings

Deliver = Callable[[], Awaitable[None]]
FenceDelivery = Callable[[WorkerReadScope, Deliver, float, Deliver], Awaitable[None]]


@dataclass(frozen=True, repr=False)
class LiveSourceDirectory:
    source: GetSource
    connection: GetConnection
    enrollment: GetEnrollment
    worker: ResolveWorker
    worker_approval: GetWorkerApproval
    fence_delivery: FenceDelivery
    owner_standing: GetOwnerStanding


def _require_context(org: str, auth: AuthInfo) -> None:
    if (
        current_auth() is not auth
        or auth.org != org
        or not settings.auth_actually_required()
        or not settings.knowledge_mirrored_sources_enabled
        or not protected_for(auth)
        or is_answer_token(auth)
        or effective_read_scope(None, auth) != "namespace"
        or bool(auth.read_user_id)
    ):
        raise WorkerReadRefused("denied")


async def _retain(auth: AuthInfo, fence: request_tail.PublicationFence, deadline: float) -> None:
    loop = asyncio.get_running_loop()
    checked = False

    async def validate() -> None:
        nonlocal checked
        checked = False
        with private_work():
            async with asyncio.timeout_at(deadline):
                _require_context(auth.org, auth)
                await session_admission.require(auth)
                _require_context(auth.org, auth)
                checked = True

    def fresh() -> bool:
        return checked and loop.time() < deadline

    # The fence rechecks source and worker authority under the publication locks.
    await validate()
    if not fresh() or not request_tail.retain_publication(validate, validate, fresh, fence=fence):
        raise WorkerReadRefused("timeout" if loop.time() >= deadline else "denied")


class _ProtectedRead:
    """One live read's authority checks. `checked_source` is the source row the latest
    check read; a frame's fence withholds it when the row has changed since."""

    def __init__(
        self,
        auth: AuthInfo,
        request: RequestedResource,
        directory: LiveSourceDirectory,
    ) -> None:
        self.auth = auth
        self.request = request
        self.directory = directory
        self.checked_source: KnowledgeSource | None = None

    async def standing(self, target: RequestedResource) -> ReaderStanding | None:
        _require_context(target.org, self.auth)
        await session_admission.require(self.auth)
        if not await authz.row_in_scope(target.org, target.namespace, Role.VIEWER):
            return None
        try:
            _, subject = await connected_accounts.own_subject(self.auth)
        except (AuthInsufficientError, ValidationError):
            # A token with no account standing (a service account, an expired session)
            # answers the op's closed status, not a transport error.
            raise WorkerReadRefused("denied") from None
        return ReaderStanding(subject)

    async def source(self, org: str, namespace: str, name: str) -> KnowledgeSource | None:
        self.checked_source = await self.directory.source(org, namespace, name)
        return self.checked_source

    async def recheck_source(self) -> None:
        # Any change to the row since the latest check, a rewrite included, withholds the
        # frame; the read must see every replica's commits.
        request = self.request
        with sequential_reads():
            row = await self.directory.source(request.org, request.namespace, request.source_name)
        if self.checked_source is None or self.checked_source != row:
            raise WorkerReadRefused("denied")

    async def fence(
        self, scope: WorkerReadScope, check: Deliver, retain_until: float, deliver: Deliver
    ) -> None:
        _require_context(scope.org, self.auth)
        loop = asyncio.get_running_loop()
        with private_work():
            start = loop.time()
            end = min(retain_until, start + settings.knowledge_source_worker_frame_timeout_s)
            if start >= end:
                # A fence refusal reaches no caller as a status, so it reads as the
                # directory fence's does.
                raise WorkerReadRefused("denied")
            # Tagged as this op's fence, not the mirror publication around it.
            async with asyncio.timeout_at(end):
                with query_tag("knowledge.source.live.fence"):
                    with sequential_reads():
                        await check()
                    # The fence rereads the source under the source lock that source
                    # writes hold exclusively, so a change committed after this check
                    # still stops the frame.
                    await self.directory.fence_delivery(scope, deliver, end, self.recheck_source)

    async def retain(self, scope: WorkerReadScope, check: Deliver, read_until: float) -> None:
        # A completed worker read gets its own bounded time for accounting and send.
        loop = asyncio.get_running_loop()
        retain_until = (
            min(read_until, loop.time()) + settings.knowledge_source_worker_publication_timeout_s
        )

        async def fence(deliver: Deliver) -> None:
            await self.fence(scope, check, retain_until, deliver)

        await _retain(self.auth, fence, retain_until)


async def protected_live_read(
    request: RequestedResource, directory: LiveSourceDirectory, *, deadline: float
) -> KnowledgeSourceLiveDocument:
    with private_work():
        auth = current_auth()
        if auth is None or not request_tail.required_active():
            raise WorkerReadRefused("denied")
        _require_context(request.org, auth)
        if not request_work.mark_mirrored():
            raise WorkerReadRefused("denied")
        read = _ProtectedRead(auth, request, directory)
        current = CurrentRead(
            request,
            read.standing,
            read.source,
            directory.connection,
            directory.enrollment,
            directory.worker_approval,
            directory.owner_standing,
        )
        return await read_selected_live(
            resolve=current.resolve, worker=directory.worker, retain=read.retain, deadline=deadline
        )
