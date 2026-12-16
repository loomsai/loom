"""Preview a worker source: prove its selection through the caller's own linked
account and say what the source will read and keep, writing nothing. A request that
names the caller's own source in `replaces` previews a new selection for that source
under its ID and the generation after the held one, and says what the change does.

The caller check comes first, so only a collection writer learns that the deployment,
its approval, the mode or team access cannot serve the source (`unavailable`)."""

from __future__ import annotations

import time
import uuid
from typing import Any

from server.auth.context import current_auth
from server.core.diagnostics import private_work
from server.knowledge.api.models_worker_setup import (
    WorkerPreviewInput,
    WorkerPreviewOutput,
    WorkerPreviewStatus,
)
from server.knowledge.app.mcp_worker_approval import WorkerSetupRefused, require_worker_writer
from server.knowledge.app.mcp_worker_read import WorkerReadRefused
from server.knowledge.app.mcp_worker_runtime import current_routes
from server.knowledge.app.mcp_worker_selection import SelectionAuthority, verify_worker_selection
from server.knowledge.app.mcp_worker_setup_source import (
    FIRST_SELECTION,
    HeldRegistration,
    SetupRefused,
    caller_agent,
    copies_outside,
    intent_of,
    recheck,
    require_registrable,
    require_replaceable,
    require_selection_only,
    resolve,
    seal_evidence,
    servable,
)
from server.knowledge.domain.mcp_worker_setup import (
    SetupRejection,
    WorkerSetupPlan,
    WorkerSetupRejected,
    plan_worker_setup,
)
from server.knowledge.domain.mcp_worker_source import WorkerFailure

# What each mode reads and keeps, as the preview states it.
_DISCLOSURES = {
    "live": (
        "Each read asks the worker for the current resource through the owner's account;"
        " Loom stores no copy and does not index it."
    ),
    "snapshot": (
        "Loom reads each resource once through the owner's account and keeps that copy,"
        " indexed and shown to the owner alone, while the worker confirms the account still"
        " reads it."
    ),
    "selected_refresh": (
        "Loom reads each resource through the owner's account and replaces its copy at most"
        " every interval; the copy is indexed and shown to the owner alone, while the worker"
        " confirms the account still reads it."
    ),
}
# Added for a source the collection's members read too.
_TEAM_DISCLOSURE = (
    " Another member reads it only through their own linked account, in the same resource"
    " realm, and only the resources the owner selected."
)
_PROOF_STATUS: dict[WorkerFailure, WorkerPreviewStatus] = {
    "denied": "denied",
    # The account must be linked again, or the worker cannot read a resource.
    "reconnect": "denied",
    "unsupported": "denied",
    "overloaded": "overloaded",
    "timeout": "timeout",
    "unavailable": "unavailable",
}


def _rejected(reason: SetupRejection) -> WorkerPreviewStatus:
    if reason in ("team_unavailable", "unsupported_mode", "storage_unqualified"):
        return "unavailable"
    # The evidence aged out between the proof and the plan.
    if reason == "selection_unverified":
        return "timeout"
    return "denied"


async def handle_worker_preview(input: WorkerPreviewInput) -> WorkerPreviewOutput:
    with private_work():
        auth = current_auth()
        if auth is None:
            return WorkerPreviewOutput(status="denied")
        try:
            owner = await require_worker_writer(auth, input.org, input.namespace)
        except WorkerSetupRefused:
            return WorkerPreviewOutput(status="denied")
        # Routes run only under the Postgres authority, fixed for the process.
        routes = current_routes()
        channel = routes.get(input.worker_id) if routes is not None else None
        if routes is None or channel is None or not servable(input):
            return WorkerPreviewOutput(status="unavailable")
        try:
            # A replacement keeps the held source's ID and takes the generation after its
            # selection's; a new source gets a new ID and the first generation.
            held = None
            source_id, generation = uuid.uuid4(), FIRST_SELECTION
            if input.replaces is None:
                await require_registrable(input.org, input.namespace, input.name, owner)
            else:
                held = await require_replaceable(input, owner)
                source_id, generation = input.replaces, held.config.selection_generation + 1
            authority = await resolve(input, owner, routes)
            expected = authority.selection(source_id, generation)

            async def current() -> SelectionAuthority | None:
                try:
                    again = await recheck(input, auth, owner, routes, held=held)
                    return again.selection(source_id, generation)
                except SetupRefused:
                    return None

            grant = await verify_worker_selection(
                expected,
                tuple(input.selection),
                mode=input.mode,
                channel=channel,
                current=current,
            )
            state = authority.state(
                caller_agent(auth),
                source_id,
                grant,
                int(time.time()),
                generation=generation,
                paused=held is not None and held.config.paused,
            )
            plan = plan_worker_setup(state, intent_of(input))
            change = await _change(held, plan) if held is not None else {}
        except SetupRefused as refusal:
            return WorkerPreviewOutput(status=refusal.status)
        except WorkerReadRefused as refusal:
            return WorkerPreviewOutput(status=_PROOF_STATUS[refusal.reason])
        except WorkerSetupRejected as refusal:
            return WorkerPreviewOutput(status=_rejected(refusal.reason))
    preview = plan.preview
    return WorkerPreviewOutput(
        status="ok",
        reader_policy=preview.reader_policy,
        stores_copy=preview.stores_copy,
        disclosure=_DISCLOSURES[plan.config.mode]
        + (_TEAM_DISCLOSURE if preview.reader_policy == "current_team_access" else ""),
        selected=len(plan.selection),
        fingerprint=plan.fingerprint,
        evidence=seal_evidence(input.name, grant),
        expires_at=preview.expires_at,
        **change,
    )


async def _change(held: HeldRegistration, plan: WorkerSetupPlan) -> dict[str, Any]:
    """What a replacement does, for its preview: how many resource ids the new selection
    adds to, takes from and shares with the held one, whether the members' links end (a
    link is bound to the selection generation) and how many stored copies the new
    selection does not hold. `denied` when the plan changes more than the selection."""
    require_selection_only(held, plan)
    before = {item.id for item in held.selection}
    after = {item.id for item in plan.selection}
    _, retiring = await copies_outside(held, plan.selection)
    return {
        "adds": len(after - before),
        "removes": len(before - after),
        "keeps": len(after & before),
        "team_links_end": plan.preview.reader_policy == "current_team_access",
        "retiring": retiring,
    }
