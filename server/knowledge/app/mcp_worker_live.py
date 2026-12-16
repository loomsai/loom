"""Transient selected reads and their publication check."""

import asyncio
import json
from collections.abc import Awaitable, Callable
from uuid import UUID

from server.core.diagnostics import private_work
from server.knowledge.api.models_source_live import KnowledgeSourceLiveDocument
from server.knowledge.app.mcp_worker_read import (
    WorkerReadChannel,
    WorkerReadRefused,
    WorkerReadScope,
)
from server.knowledge.domain.mcp_identity import resource_uri
from server.knowledge.domain.source_fields import display_link

# not a setting: the fixed document ceiling leaves room for the transport envelope.
_MAX_LIVE_DOCUMENT_WIRE_BYTES = 16 * 1024 * 1024

ResolveScope = Callable[[], Awaitable[WorkerReadScope]]
ResolveWorker = Callable[[UUID], WorkerReadChannel | None]
RetainPublication = Callable[
    [WorkerReadScope, Callable[[], Awaitable[None]], float], Awaitable[None]
]


def _check_publication_size(document: KnowledgeSourceLiveDocument) -> None:
    fields = document.model_dump(mode="json")
    # MCP sends a JSON value and an escaped copy as text. ASCII escaping
    # bounds the larger of the HTTP and MCP document encodings.
    value = json.dumps(fields, ensure_ascii=True)
    # `value` is ASCII with its control characters escaped, so its escaped copy adds
    # two quotes and one backslash per backslash or quote: counted, not built.
    escaped = len(value) + 2 + value.count("\\") + value.count('"')
    if len(value) + escaped > _MAX_LIVE_DOCUMENT_WIRE_BYTES:
        raise WorkerReadRefused("unsupported")


async def read_selected_live(
    *,
    resolve: ResolveScope,
    worker: ResolveWorker,
    retain: RetainPublication,
    deadline: float,
) -> KnowledgeSourceLiveDocument:
    """Read the resource, check its wire size, and retain its publication fence before
    returning it."""
    try:
        with private_work():
            async with asyncio.timeout_at(deadline):
                scope = await resolve()
                channel = worker(scope.worker_id)
                if channel is None:
                    raise WorkerReadRefused("unavailable")
                read = await channel.run(scope, require_current=resolve)

                async def validate() -> None:
                    if await resolve() != scope:
                        raise WorkerReadRefused("denied")

                document = KnowledgeSourceLiveDocument(
                    source_id=scope.source_id,
                    resource_id=scope.resource_id,
                    uri=resource_uri(str(scope.source_id), scope.resource_id),
                    source_link=display_link(read.document.source_link),
                    fetched_at=read.fetched_at,
                    title=read.document.title,
                    text=read.document.text,
                    mime_type=read.document.mime_type,
                )
            _check_publication_size(document)
            await retain(scope, validate, deadline)
            return document
    except TimeoutError:
        raise WorkerReadRefused("timeout") from None
