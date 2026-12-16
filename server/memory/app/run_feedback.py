"""What a closing run writes back into memory: usage events on the rows it
relied on, one procedure run per procedure it followed, and its reflection
with the edges to what the reflection rests on. `run.complete` decides what
to write and calls these with plain values; `run.retract_credit` cancels the
usage labels again."""

from __future__ import annotations

from collections.abc import AsyncIterator, Iterable
from contextlib import AsyncExitStack, asynccontextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import server.memory.store as memory_repo
from server.core import lease_writes, leases, rmt_carry
from server.core.datetimes import naive_utc_now
from server.core.errors import BackendUnavailableError, OverloadedError
from server.erasure.domain.step_claims import StepClaimBusy, step_holder
from server.memory.api.models_crud import MemorySetInput
from server.memory.api.models_graph import MemoryLinkInput
from server.memory.api.models_procedure import ProcedureRecordRunInput
from server.memory.app import ops as memory_ops
from server.memory.app import procedure as procedure_handlers
from server.memory.app import write as write_mod
from server.memory.app.provenance import label_actor
from server.memory.store import usage as usage_store
from server.memory.store import usage_credit
from server.observability.budgets import request_time_left_s
from server.settings import settings


async def record_usage(
    *,
    memory_id: str,
    org: str,
    namespace: str,
    event_type: str,
    event_count: int,
    agent: str,
    run_id: str,
    ch: Any,
) -> None:
    """One label of the run, stamped with the run and the caller's principal, so
    `run.retract_credit` can cancel it."""
    await memory_repo.record_usage_event(
        memory_id=memory_id,
        org=org,
        namespace=namespace,
        event_type=event_type,
        event_count=event_count,
        agent=agent,
        run_id=run_id,
        actor=label_actor(),
        ch=ch,
    )


@dataclass(frozen=True, slots=True)
class CreditRetraction:
    """What one retraction cancelled: distinct memories per label kind whose credit it
    took back, the compensating events sent (a retried insert of the same block lands
    once), and whether credit is left in scope past `limit`."""

    used: int
    evidence: int
    harm: int
    events_written: int
    more: bool


async def retract_credit(
    org: str,
    namespace: str,
    *,
    ts_from: datetime,
    run_id: str | None = None,
    since: datetime | None = None,
    until: datetime | None = None,
    actors: list[str] | None = None,
    dry_run: bool,
    limit: int,
    ch: Any = None,
) -> CreditRetraction:
    """Cancel every label in scope that still counts: a run's (`run_id`), else the
    ones credited in [since, until), only `actors`' when given. Each non-zero net gets
    one event of the opposite count, so a second call finds nothing left.

    The namespace's retractions run one at a time, from the read to the insert, on every
    replica: two over overlapping scopes (an admin's and a writer's on one run, two
    windows) would read the same nets and both cancel them. The insert is fenced to end
    before the claim does, and one left unanswered (a cancelled call, a lost reply) keeps
    the claim until it can no longer commit, so the next retraction reads what it
    wrote. OverloadedError (503) when another keeps the claim past the wait; the lease
    store's refusal, an unanswered insert and a label of this process's buffer that did
    not land in time are 503s too, and so is a retraction that finds a mutation of the
    usage events still running or cannot read the mutation queue (BackendUnavailableError,
    Retry-After 5 s)."""
    # This process's buffered labels land first, so a retraction right after a
    # run.complete on the same process cancels them too. One that cannot land would be
    # left counting after the retraction: refuse instead. The wait is the op's budget
    # left, and never less than a flush loop's insert already sending takes to answer.
    wait_s = max(
        request_time_left_s("run.retract_credit"),
        settings.ch_batched_insert_background_wait_max_ms / 1000 + 0.1,
    )
    if not await usage_store.labels_landed(wait_s):
        raise BackendUnavailableError("this process's usage labels have not landed; retry")

    # A dry run writes nothing, so it waits for no other retraction.
    claim = (
        nullcontext(True)
        if dry_run
        else leases.holding(
            _claim_name(org, namespace),
            ttl_s=lease_writes.lease_ttl_s(rmt_carry.send_bound_s()),
            wait_s=10,
            ch=ch,
            settle_writes=True,
        )
    )
    async with claim as held:
        if not held:
            raise OverloadedError(
                "another credit retraction or an erasure holds this namespace's claim; retry"
            )
        # An erasure step's mutation that outlived its claim (its wait ran out, or it lost
        # the lease) may have rewritten a compensation's run and principal but not its
        # label's yet: read then, the label nets alone and is cancelled again. Every
        # erasure mutation of a namespace's events starts under its claim, so while this
        # retraction holds it only such a mutation is left to wait for.
        if not dry_run and await usage_credit.mutation_running(ch):
            raise BackendUnavailableError(
                "a mutation of the usage events is still running; retry", retry_after_s=5
            )
        groups = await usage_credit.net_credit(
            org,
            namespace,
            ts_from=ts_from,
            run_id=run_id,
            since=since,
            until=until,
            actors=actors,
            limit=limit + 1,
            ch=ch,
        )
        more, groups = len(groups) > limit, groups[:limit]
        rows = usage_credit.compensating_rows(org, namespace, groups, now=naive_utc_now())
        if not dry_run:
            await usage_credit.insert_compensation(
                rows, token=usage_credit.compensation_token(org, namespace, groups), ch=ch
            )

    def memories(kind: str) -> int:
        # A group below zero is an over-cancel put back, not a credit retracted.
        return len({str(g["mid"]) for g in groups if g["event_type"] == kind and g["net"] > 0})

    return CreditRetraction(
        used=memories("used"),
        evidence=memories("evidence"),
        harm=memories("harm"),
        events_written=0 if dry_run else len(rows),
        more=more,
    )


def _claim_name(org: str, namespace: str) -> str:
    return f"run.retract_credit/{org}/{namespace}"


class ClaimBusyError(StepClaimBusy):
    """A namespace's credit-retraction claim stayed taken past an erasure step's wait
    (`retractions_held`). Another erasure's step keeps it for at most one mutation wait;
    a retraction's holder is the process's own (`leases.default_holder`)."""

    def __init__(self, namespace: str, *, holder: str | None, saga: str) -> None:
        super().__init__(
            f"namespace {namespace}: a credit retraction or another erasure holds its claim; "
            "recovery retries",
            holder=holder,
            saga=saga,
        )


@asynccontextmanager
async def retractions_held(
    org: str, namespaces: Iterable[str], *, saga: str
) -> AsyncIterator[None]:
    """Each namespace's retraction claim, for an erasure step that rewrites its usage
    events, renewed until the step's mutation has settled however long it runs. A
    retraction holds it from its read until its compensation can no longer land, so none
    lands after the step. ClaimBusyError when a claim stays taken past 30 s, as another
    erasure's step keeps it while its mutation runs: the claims taken first are released
    and the step fails. Each claim's holder names `saga` (the erasure id; '' outside a
    saga), so the step that finds a claim held can tell an erasure's step, and another
    run of its own saga, from a retraction."""
    holder = step_holder(saga, leases.default_holder())
    async with AsyncExitStack() as stack:
        for ns in sorted(set(namespaces)):
            try:
                await stack.enter_async_context(
                    leases.cluster_lease(
                        _claim_name(org, ns),
                        ttl_s=lease_writes.lease_ttl_s(rmt_carry.send_bound_s()),
                        wait_s=30,
                        holder=holder,
                    )
                )
            except leases.LeaseBusy as e:
                raise ClaimBusyError(ns, holder=e.holder, saga=saga) from e
        yield


async def run_has_labels(org: str, namespace: str, run_id: str, *, ch: Any = None) -> bool:
    """Whether any label a retraction could reach names the run in the namespace."""
    return await usage_credit.run_has_labels(org, namespace, run_id, ch=ch)


async def record_procedure_run(
    *,
    org: str,
    namespace: str,
    agent: str,
    user_id: str,
    session_id: str,
    memory_key: str,
    ok: bool,
    note: str,
    duration_ms: int,
) -> None:
    """One row in the procedure's run ledger. The path is empty and the step
    and token counts zero: a run report knows how the run ended and its wall
    clock, not which steps were visited."""
    await procedure_handlers.handle_procedure_record_run(
        ProcedureRecordRunInput(
            org=org,
            namespace=namespace,
            agent=agent,
            user_id=user_id,
            session_id=session_id,
            memory_key=memory_key,
            path=[],
            ok=ok,
            note=note,
            steps_taken=0,
            duration_ms=duration_ms,
        )
    )


async def write_reflection(
    *,
    org: str,
    namespace: str,
    agent: str,
    user_id: str,
    session_id: str,
    run_id: str,
    memory_key: str,
    value: dict[str, Any],
    tags: list[str],
    confidence: float,
    ttl_seconds: int | None,
) -> None:
    """The run's `reflection` memory, through the normal memory.set path
    (blacklist, embedding, provenance) under the run's own identity."""
    await write_mod.handle_memory_set(
        MemorySetInput(
            org=org,
            namespace=namespace,
            agent=agent,
            user_id=user_id,
            session_id=session_id,
            run_id=run_id,
            memory_key=memory_key,
            memory_type="reflection",
            value=value,
            tags=tags,
            confidence=confidence,
            source_trace=f"run:{run_id}",
            ttl_seconds=ttl_seconds,
        )
    )


async def link_derived_from(
    *,
    org: str,
    namespace: str,
    from_key: str,
    to_key: str,
    explanation: str,
    confidence: float,
    run_id: str,
) -> None:
    await memory_ops.handle_memory_link(
        MemoryLinkInput(
            org=org,
            namespace=namespace,
            from_key=from_key,
            to_key=to_key,
            relation="derived_from",
            explanation=explanation,
            confidence=confidence,
            run_id=run_id,
        )
    )
