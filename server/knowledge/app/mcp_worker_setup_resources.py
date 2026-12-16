"""List or search the resources of the caller's own worker account, storing nothing.

The caller check comes first, so only a collection writer in a protected session learns
anything of the deployment, the approval or the account. The answer is ids and titles of
a private source: the call is marked before the worker is asked, and no document, source,
selection, copy or cache is written. No pooled Postgres connection is held while the
worker answers: each read borrows one and returns it."""

from __future__ import annotations

from server.auth.context import current_auth
from server.core import request_work
from server.core.diagnostics import private_work
from server.knowledge.api.models_worker_setup import (
    WorkerResourceChoice,
    WorkerResourcesInput,
    WorkerResourcesOutput,
)
from server.knowledge.app.mcp_worker_approval import WorkerSetupRefused, require_worker_writer
from server.knowledge.app.mcp_worker_read import WorkerAccountScope, WorkerReadRefused
from server.knowledge.app.mcp_worker_runtime import current_routes
from server.knowledge.app.mcp_worker_setup_source import SetupRefused, account_scope


async def handle_worker_resources(input: WorkerResourcesInput) -> WorkerResourcesOutput:
    with private_work():
        auth = current_auth()
        if auth is None:
            return WorkerResourcesOutput(status="denied")
        try:
            owner = await require_worker_writer(auth, input.org, input.namespace)
            # Every answer from here on is marked as text of a private source.
            if not request_work.mark_mirrored():
                return WorkerResourcesOutput(status="denied")
            # Routes run only under the Postgres authority, fixed for the process.
            routes = current_routes()
            channel = routes.get(input.worker_id) if routes is not None else None
            if routes is None or channel is None:
                return WorkerResourcesOutput(status="unavailable")
            account = await account_scope(input, owner, routes)

            async def current() -> WorkerAccountScope:
                # The caller check again, then the account of whoever it finds.
                again = await require_worker_writer(auth, input.org, input.namespace)
                return await account_scope(input, again, routes)

            page = await channel.resources(
                account, query=input.query, cursor=input.cursor, require_current=current
            )
        except WorkerSetupRefused:
            return WorkerResourcesOutput(status="denied")
        except SetupRefused as refusal:
            # The account read answers no `name_taken`, the one status outside this op's.
            status = "denied" if refusal.status == "name_taken" else refusal.status
            return WorkerResourcesOutput(status=status)
        except WorkerReadRefused as refusal:
            return WorkerResourcesOutput(status=refusal.reason)
    return WorkerResourcesOutput(
        status="ok",
        items=[WorkerResourceChoice(id=item.id, title=item.title) for item in page.items],
        next_cursor=page.next_cursor,
        complete=page.complete,
    )
