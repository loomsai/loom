"""Register the worker source a preview showed, on the caller's own linked account.

The caller check comes first, as for the preview. Under the namespace's source lease,
which serializes every write of its sources, the registration checks the collection, the
erasure ledger and the name as `knowledge.source.add` does, the caller and the account
and approval again with their Postgres rows locked, and the preview's evidence against
them, then writes the one active worker row any path writes
(`sources.insert_worker_registration`) before the locks go (`account_fence`).

A request that names the caller's own source in `replaces` writes the previewed
selection as that source's next version instead (`_replace`): the name is held, so the
free-name check and the source quota do not apply, and every other check does."""

from __future__ import annotations

import dataclasses
import time
from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID

from server.auth.context import current_auth
from server.core.ch import sequential_reads
from server.core.datetimes import naive_utc_now_seconds
from server.core.diagnostics import private_work
from server.core.errors import OverloadedError
from server.knowledge.api.models_worker_setup import (
    WorkerRegisterInput,
    WorkerRegisterOutput,
    WorkerRegisterStatus,
)
from server.knowledge.app import sources as source_ops
from server.knowledge.app.mcp_worker_approval import WorkerSetupRefused, require_worker_writer
from server.knowledge.app.mcp_worker_runtime import current_routes
from server.knowledge.app.mcp_worker_setup_source import (
    FIRST_SELECTION,
    EvidenceStale,
    HeldRegistration,
    SetupRefused,
    account_fence,
    caller_agent,
    copies_outside,
    intent_of,
    open_evidence,
    require_caller,
    require_registrable,
    require_replaceable,
    require_selection_only,
    servable,
)
from server.knowledge.domain.mcp_identity import ResourceIdentity, selection_sha256
from server.knowledge.domain.mcp_worker_setup import (
    SetupRejection,
    VerifiedSelectionGrant,
    WorkerSetupPlan,
    WorkerSetupRejected,
    confirm_worker_setup,
)
from server.knowledge.domain.mcp_worker_source import WorkerSourceRefused, encode_worker_source
from server.knowledge.store import sources as source_store

if TYPE_CHECKING:
    from server.auth.jwt import AuthInfo
    from server.knowledge.app.mcp_worker_routes import WorkerRoutes


def _rejected(reason: SetupRejection) -> WorkerRegisterStatus:
    if reason in ("team_unavailable", "unsupported_mode", "storage_unqualified"):
        return "unavailable"
    # The preview no longer matches, or its evidence expired or no longer matches the
    # account, approval or selection.
    if reason in ("stale_preview", "selection_unverified"):
        return "stale"
    return "denied"


async def handle_worker_register(input: WorkerRegisterInput) -> WorkerRegisterOutput:
    with private_work():
        auth = current_auth()
        if auth is None:
            return WorkerRegisterOutput(status="denied")
        try:
            owner = await require_worker_writer(auth, input.org, input.namespace)
        except WorkerSetupRefused:
            return WorkerRegisterOutput(status="denied")
        routes = current_routes()
        if routes is None or not servable(input):
            return WorkerRegisterOutput(status="unavailable")
        try:
            grant = open_evidence(input, input.evidence)
            async with source_ops.sources_lease(input.org, input.namespace):
                if input.replaces is not None:
                    return await _replace(input, auth, owner, routes, grant)
                with sequential_reads():
                    await require_registrable(input.org, input.namespace, input.name, owner)
                # Stamped before the caller's authority is checked: an owner erasure keeps
                # only rows registered at or after its revocation cutoff, so one whose
                # authority came before that cutoff must not carry a later stamp.
                registered_at = naive_utc_now_seconds()
                # Pooled reads the knowledge lock does not fence run before its transaction.
                await require_caller(input, auth, owner)
                async with account_fence(input, owner, routes) as authority:
                    state = authority.state(
                        caller_agent(auth),
                        grant.source_id,
                        grant,
                        int(time.time()),
                        generation=FIRST_SELECTION,
                    )
                    plan = confirm_worker_setup(
                        input.fingerprint, state=state, intent=intent_of(input)
                    )
                    await _write(input, plan, registered_at)
        except EvidenceStale:
            return WorkerRegisterOutput(status="stale")
        except SetupRefused as refusal:
            return WorkerRegisterOutput(status=refusal.status)
        except WorkerSetupRejected as refusal:
            return WorkerRegisterOutput(status=_rejected(refusal.reason))
        except WorkerSourceRefused:
            return WorkerRegisterOutput(status="denied")
        except OverloadedError:
            return WorkerRegisterOutput(status="overloaded")
    return WorkerRegisterOutput(status="ok", source_id=plan.source_id, name=input.name)


async def _replace(
    input: WorkerRegisterInput,
    auth: AuthInfo,
    owner: str,
    routes: WorkerRoutes,
    grant: VerifiedSelectionGrant,
) -> WorkerRegisterOutput:
    """Write the previewed selection as the next version of the caller's own source, under
    the sources lease the caller holds. The evidence must be for that source and for the
    generation after the held one; evidence for the held generation and selection is the
    same registration sent again, answered as the first time with no write. The plan is
    confirmed against the held registration's ID, next generation and pause flag, so a
    source paused, resumed or replaced since the preview answers `stale`. The row keeps
    the held ID, creation time and creator: an owner erasure whose cutoff covered the
    registration still covers it."""
    if grant.source_id != input.replaces:
        raise EvidenceStale()
    with sequential_reads():
        held = await require_replaceable(input, owner)
    generation = held.config.selection_generation
    sent = selection_sha256(tuple(input.selection))
    if (
        generation == grant.selection_generation
        and selection_sha256(held.selection) == grant.resources_sha256 == sent
    ):
        return await _replaced(held, held.selection)
    if generation + 1 != grant.selection_generation:
        raise EvidenceStale()
    await require_caller(input, auth, owner)
    async with account_fence(input, owner, routes) as authority:
        state = authority.state(
            caller_agent(auth),
            grant.source_id,
            grant,
            int(time.time()),
            generation=generation + 1,
            paused=held.config.paused,
        )
        plan = confirm_worker_setup(input.fingerprint, state=state, intent=intent_of(input))
        require_selection_only(held, plan)
        row = encode_worker_source(
            org=plan.caller.org,
            namespace=plan.namespace,
            name=input.name,
            source_id=plan.source_id,
            owner=plan.caller.subject,
            config=plan.config,
            selection=plan.selection,
        )
        source = held.source
        await source_store.insert_worker_registration(
            dataclasses.replace(row, created_at=source.created_at, created_by=source.created_by)
        )
    return await _replaced(held, plan.selection)


async def _replaced(
    held: HeldRegistration, selection: tuple[ResourceIdentity, ...]
) -> WorkerRegisterOutput:
    """A replacement's answer: the held source, and what its stored copies come to under
    `selection`. Nothing is queued: the source's next turn retires the copies the
    selection does not hold."""
    stored, retiring = await copies_outside(held, selection)
    return WorkerRegisterOutput(
        status="ok",
        source_id=UUID(held.source.source_id),
        name=held.source.name,
        copies="retiring" if retiring else "kept" if stored else "none",
        retiring=retiring,
    )


async def _write(input: WorkerRegisterInput, plan: WorkerSetupPlan, created_at: datetime) -> None:
    """Write the confirmed plan, never the submitted fields, as the registry's row."""
    row = encode_worker_source(
        org=plan.caller.org,
        namespace=plan.namespace,
        name=input.name,
        source_id=plan.source_id,
        owner=plan.caller.subject,
        config=plan.config,
        selection=plan.selection,
    )
    # A registration starts on no sync state, never on the one a removed source of this
    # name left, which its list entry would answer as its own; reset before the row goes
    # active.
    await source_store.write_state(
        plan.caller.org,
        plan.namespace,
        input.name,
        source_id=str(plan.source_id),
        state_value="",
        detail={},
    )
    await source_store.insert_worker_registration(dataclasses.replace(row, created_at=created_at))
