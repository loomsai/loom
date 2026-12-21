"""The namespace worklist: what waits for a person's decision in one namespace, by
kind, read-only.

Under the Postgres memory authority every read runs inside the published barrier, as
the inventory's do: the call is refused rather than answered from a projection behind
the authority. The op is in neither read-scope list, so a token narrowed below the
namespace is refused before the handler runs: the served table has no user or session
column to narrow the counts by. The op takes the viewer role and withholds by kind: a
kind whose listing role is above the caller's role on the namespace is named and never
counted.
"""

from __future__ import annotations

from contextlib import nullcontext

from server.auth.context import current_auth
from server.core.ch import sequential_reads
from server.core.datetimes import naive_utc_now_seconds
from server.core.errors import ValidationError
from server.identity.api.models_worklist import (
    NamespaceWorklistInput,
    NamespaceWorklistOutput,
    WorklistEntry,
    WorklistItem,
    WorklistKind,
    WorklistNotListed,
)
from server.identity.app.request_scope import request_scope
from server.knowledge.app.drafts import open_draft_out
from server.memory.app import link_suggestions, worklist
from server.memory.app.decision_trust import apply_page_trust
from server.memory.app.search import pg_validation
from server.memory.domain.worklist import (
    GRADED_COVERS,
    LINK_SUGGESTION,
    SERVED_COVERS,
    UPSTREAM_CHANGED,
    Caller,
    Entry,
)
from server.operations.base import Role
from server.settings import settings


async def caller_on(org: str, namespace: str) -> Caller:
    """The highest of admin, writer and viewer the token holds on the namespace, asked
    of the gate, with the token's subject. With no principal the role is admin where the
    deployment requires no auth and viewer otherwise: a role that cannot be verified
    withholds the kinds above it."""
    from server.auth.authz import CachedGate

    auth = current_auth()
    if auth is None:
        return Caller("viewer" if settings.auth_actually_required() else "admin", "")
    gate = CachedGate(auth, org)
    for role in (Role.ADMIN, Role.WRITER):
        if await gate.admits(namespace, role):
            return Caller(role.name.lower(), auth.subject)
    return Caller("viewer", auth.subject)


async def handle_namespace_worklist(input: NamespaceWorklistInput) -> NamespaceWorklistOutput:
    """List what waits for a person's decision in one namespace, by kind."""
    if input.upstream_key is not None and input.kinds != [UPSTREAM_CHANGED]:
        raise ValidationError(
            f'upstream_key is taken only with kinds: ["{UPSTREAM_CHANGED}"]',
            reason="field_not_allowed",
            field="upstream_key",
        )
    caller = await caller_on(input.org, input.namespace)
    # A count asked right after a decision (`fresh`) reads sequentially, so whichever
    # replica answers holds the decision.
    with sequential_reads() if input.fresh else nullcontext():
        async with pg_validation.published_reads(input.org, [input.namespace]):
            computed_at = naive_utc_now_seconds()
            found = await worklist.waiting(
                input.org,
                input.namespace,
                input.window_days,
                input.limit,
                request_scope(),
                caller=caller,
                kinds=input.kinds,
                upstream_key=input.upstream_key,
                count_only=input.count_only,
            )
            items = [WorklistItem(**vars(item)) for item in found.items]
            await worklist.apply_kind_states(input.org, input.namespace, items, request_scope())
        # A decision's trust fields, one read for the page; the items are the namespace's.
        await apply_page_trust(
            input.org, [(i, {**vars(i), "namespace": input.namespace}) for i in items]
        )
    paused = (
        await link_suggestions.paused_reason(input.org, input.namespace)
        if any(c.kind.kind == LINK_SUGGESTION for c in found.kinds)
        else None
    )
    return NamespaceWorklistOutput(
        org=input.org,
        namespace=input.namespace,
        computed_at=computed_at,
        window_days=input.window_days,
        kinds=[
            WorklistKind(
                kind=c.kind.kind,
                total=c.total,
                truncated=c.total > input.limit,
                reason=c.kind.reason,
                settle_op=c.kind.settle_op,
                settle_role=c.kind.settle_role,
                listing_role=c.kind.listing_role,
                capped=c.capped,
                groups_total=c.groups,
                open_conflicts=c.open_conflicts,
                paused_reason=paused if c.kind.kind == LINK_SUGGESTION else None,
            )
            for c in found.kinds
        ],
        items=items,
        entries=[_entry_out(entry) for entry in found.entries],
        not_listed=[WorklistNotListed(**vars(kind)) for kind in found.not_listed],
        unknown_kinds=found.unknown_kinds,
        served_recorded=found.served_total > 0,
        served_covers=SERVED_COVERS,
        served_total=found.served_total,
        runs_evidence=found.runs_evidence,
        graded_covers=GRADED_COVERS,
        fallback_steward=found.fallback_steward,
        fallback_problem=found.fallback_problem,
    )


def _entry_out(entry: Entry) -> WorklistEntry:
    waiting = entry.open_drafts
    served = [open_draft_out(d) for d in waiting] if waiting is not None else None
    return WorklistEntry(**{**vars(entry), "open_drafts": served})
