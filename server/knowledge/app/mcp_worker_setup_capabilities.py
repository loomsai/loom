"""Read what the server behind the caller's own worker account supports, storing nothing.

The caller check comes first, so only a collection member in a protected session learns
anything of the deployment, the approval or the account. The source worker computes the
eight words from what the server advertises and what the reviewed profile maps; it runs no
tool, and a tool's description or hint changes no word. Nothing is written or cached: two
calls ask the server twice and may differ. No pooled Postgres connection is held while the
worker answers: each read borrows one and returns it."""

from __future__ import annotations

from server.auth.context import current_auth
from server.core.diagnostics import private_work
from server.knowledge.api.models_worker_setup import (
    WorkerCapabilitiesInput,
    WorkerCapabilitiesOutput,
)
from server.knowledge.app.mcp_worker_approval import WorkerSetupRefused, require_worker_member
from server.knowledge.app.mcp_worker_read import WorkerAccountScope, WorkerReadRefused
from server.knowledge.app.mcp_worker_runtime import current_routes
from server.knowledge.app.mcp_worker_setup_source import SetupRefused, account_scope


async def handle_worker_capabilities(input: WorkerCapabilitiesInput) -> WorkerCapabilitiesOutput:
    with private_work():
        auth = current_auth()
        if auth is None:
            return WorkerCapabilitiesOutput(status="denied")
        try:
            owner = await require_worker_member(auth, input.org, input.namespace)
            # Routes run only under the Postgres authority, fixed for the process.
            routes = current_routes()
            channel = routes.get(input.worker_id) if routes is not None else None
            if routes is None or channel is None:
                return WorkerCapabilitiesOutput(status="unavailable")
            account = await account_scope(input, owner, routes)

            async def current() -> WorkerAccountScope:
                # The caller check again, then the account of whoever it finds.
                again = await require_worker_member(auth, input.org, input.namespace)
                return await account_scope(input, again, routes)

            report = await channel.capabilities(account, require_current=current)
        except WorkerSetupRefused:
            return WorkerCapabilitiesOutput(status="denied")
        except SetupRefused as refusal:
            # The account read answers no `name_taken`, the one status outside this op's.
            status = "denied" if refusal.status == "name_taken" else refusal.status
            return WorkerCapabilitiesOutput(status=status)
        except WorkerReadRefused as refusal:
            return WorkerCapabilitiesOutput(status=refusal.reason)
    return WorkerCapabilitiesOutput(status="ok", **report.capabilities.model_dump())
