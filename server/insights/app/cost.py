"""Cost plane handlers (`cost.summary`, `cost.budget_status`) — read the
agent_cost_rollup_daily (refreshed once a minute) plus the live tail
of the agent_events rows past each month's mark, so a readout is exact at
any instant.

Wire models are imported lazily inside the handlers to keep the
operations→handlers layering acyclic.
"""

from __future__ import annotations

import asyncio
import logging
import math
import weakref
from collections import defaultdict
from collections.abc import AsyncIterator, Coroutine, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any

from server.core import pg
from server.core.background import gather_or_cancel
from server.core.ch import CHClient, get_client
from server.core.naming import named
from server.core.repo_base import _CHClient
from server.core.slots import LoopSemaphores, loop_semaphore, org_shared_slot
from server.insights.api.models_cost import (
    GROUP_BY_VALUES,
    TOP_OPS,
    TURN_DIMS,
    BudgetStatusInput,
    BudgetStatusOutput,
    CostAgentSummaryInput,
    CostAgentSummaryOutput,
    CostAgentSummaryRow,
    CostRecordTurnsInput,
    CostRecordTurnsOutput,
    CostSummaryInput,
    CostSummaryOutput,
    CostSummaryRow,
)
from server.insights.domain import usage_measures as measures_domain
from server.insights.store import cost as cost_store
from server.insights.store import usage_measures
from server.observability.budget_shape import note_budget_shape
from server.observability.budgets import request_time_left_s
from server.settings import settings

if TYPE_CHECKING:
    from clickhouse_connect.driver.external import ExternalData

    from server.auth.context import OrgScopeFilter

log = logging.getLogger(__name__)

# The events-only dimensions (memory_key, user_id, model, traffic_class,
# instance_label, build_commit, bot, source, idp_group), the cache columns and
# `response_tokens` exist only on the direct scan; a roll-up row reads them as None / 0.
_SCAN_DIMS = (
    "memory_key",
    "user_id",
    "model",
    "traffic_class",
    "instance_label",
    "build_commit",
    "bot",
    "source",
    "idp_group",
)
# Ordinary clock skew; a turn dated further ahead counts in turns_dated_ahead.
_AHEAD_SLACK = timedelta(seconds=5)
# The group read slots, one registry per value of cost_group_reads_max_concurrent, so a
# changed value applies to the summaries that start after it.
_GROUP_READS: defaultdict[int, LoopSemaphores] = defaultdict(weakref.WeakKeyDictionary)
_GROUP_READS_BY_ORG: dict[str, int] = {}  # org -> slots held; a key is deleted at 0
_GROUP_READS_ORG_BUSY = (
    "too many cost.summary reads by idp_group at once for this organization; retry shortly"
)


def _is_platform_admin() -> bool:
    """Only a token that wields platform_admin (`AuthorizationClaims.wielded_roles`) sees
    private spend detail."""
    from server.auth.context import current_auth
    from server.operations.base import Role

    auth = current_auth()
    return auth is not None and auth.has_role(Role.PLATFORM_ADMIN)


def _marked_costs_allowed(input: CostSummaryInput) -> bool:
    """Only a verified operator or complete namespace-day totals include marked spend."""
    if _is_platform_admin():
        return True
    dims = set(input.group_by)
    return (
        bool(dims)
        and dims <= {"namespace", "day"}
        and (bool(input.namespace) or "namespace" in dims)
        and (input.from_date == input.to_date or "day" in dims)
        and all(
            value is None
            for value in (
                input.agent,
                input.operation,
                named(input.user_id),
                input.traffic_class,
                input.instance_label,
            )
        )
    )


def _summary_row(
    r: dict[str, Any], *, scan: bool, names: Mapping[str, str], **fields: Any
) -> CostSummaryRow:
    """The row of `r`, with `fields` (a turn row's own) set beside its columns."""
    # A marked-only total has no ordinary latency samples.
    lat_q = [float(q) if math.isfinite(float(q)) else 0.0 for q in (r["lat_q"] or [])]
    dims: dict[str, Any] = {d: r.get(d) for d in _SCAN_DIMS} if scan else {}
    # A source row's name, '' for a source `names` does not name (`_source_names`).
    source = r.get("source")
    return CostSummaryRow(
        namespace=r.get("namespace"),
        agent=r.get("agent"),
        day=r.get("day"),
        operation=r.get("operation"),
        **dims,
        source_name=None if source is None else names.get(source, ""),
        ops=int(r["ops"]),
        errors=int(r["errors"]),
        tokens=int(r["tokens"]),
        embed_tokens=int(r["embed_tokens"]),
        cost_usd=float(r["cost_usd"]),
        latency_p50_ms=float(lat_q[0]) if lat_q else 0.0,
        latency_p95_ms=float(lat_q[1]) if lat_q else 0.0,
        latency_p99_ms=float(lat_q[2]) if lat_q else 0.0,
        cache_hits=int(r.get("cache_hits") or 0) if scan else 0,
        cache_saved_usd=float(r.get("cache_saved_usd") or 0.0) if scan else 0.0,
        response_tokens=int(r.get("response_tokens") or 0) if scan else None,
        unpriced_ops=int(r["unpriced_ops"]),
        storage_bytes=r.get("storage_bytes"),
        index_memory_bytes=r.get("index_memory_bytes"),
        compute_cpu_s=r.get("compute_cpu_s"),
        estimated_cost_usd=r.get("estimated_cost_usd"),
        **fields,
    )


def _turn_row(r: dict[str, Any], *, dim: str) -> CostSummaryRow:
    """A `turn_rows` row: the summary's columns and the turn's own. The undeclared group
    ('') is many turns, so it has no time to first evidence."""
    key = str(r["turn_key"])
    ops, counts = r["op_counts"]
    top = sorted(zip(ops, counts, strict=True), key=lambda p: (-int(p[1]), p[0]))[:TOP_OPS]
    start_ms = int(r["start_ms"])
    evidence = key != "" and int(r["evidence_calls"]) > 0
    return _summary_row(
        r,
        scan=True,
        names={},
        **{dim: key},
        started_at=datetime.fromtimestamp(start_ms / 1000, UTC),
        calls=int(r["calls"]),
        calls_empty=int(r["calls_empty"]),
        loom_ms=round(float(r["loom_ms"])),
        provider_wait_ms=round(float(r["provider_wait_ms"])),
        # minIf answers 0 when no read returned items: `evidence_calls` says whether one did.
        first_evidence_ms=int(r["evidence_ms"]) - start_ms if evidence else None,
        # Validated into OpCount with the row, in one pass.
        top_ops=[{"op": str(op), "n": int(n)} for op, n in top],
    )


async def _turn_summary(
    input: CostSummaryInput, dim: str, where: str, params: dict[str, Any], ch: CHClient
) -> CostSummaryOutput:
    """The summary by turn, run or session: one events scan, no roll-up, so the response
    cache's totals come from its rows."""
    note_budget_shape("turns")
    raw = await cost_store.turn_rows(
        where,
        params,
        dim=dim,
        include_cache=input.include_cache,
        include_marked=_marked_costs_allowed(input),
        ch=ch,
    )
    rows = [_turn_row(r, dim=dim) for r in raw]
    return CostSummaryOutput(
        rows=rows,
        total_ops=sum(r.ops for r in rows),
        total_errors=sum(r.errors for r in rows),
        total_unpriced_ops=sum(r.unpriced_ops for r in rows),
        total_cost_usd=sum(r.cost_usd for r in rows),
        cache_hits=sum(r.cache_hits for r in rows),
        cache_saved_usd=round(sum(r.cache_saved_usd for r in rows), 6),
        group_by_values=list(GROUP_BY_VALUES),
    )


async def _index_memory(
    org: str, namespace: str | None, scope: OrgScopeFilter | None
) -> dict[str, int]:
    """Each namespace's loaded vector index bytes, the document and memory planes' read
    side by side and summed; an org-wide read keeps the namespaces `scope` admits."""
    from server.auth.context import admitted
    from server.core.vectors.index.build import graph_bytes_by_namespace
    from server.knowledge.app.vector_index_build import DOCUMENTS
    from server.memory.app.vector_index_build import MEMORY

    names = [namespace] if namespace else None
    planes = await gather_or_cancel(
        *(graph_bytes_by_namespace(plane, org, names) for plane in (DOCUMENTS, MEMORY))
    )
    held: dict[str, int] = {}
    for graphs in planes:
        for ns, n in graphs.items():
            held[ns] = held.get(ns, 0) + n
    if scope is not None and held:
        kept = set(await admitted(scope, list(held)))
        held = {ns: n for ns, n in held.items() if ns in kept}
    return held


async def _not_read() -> None:
    """A measure the summary was not asked for."""


async def _measures_and_names(
    input: CostSummaryInput,
    raw_rows: list[dict[str, Any]],
    *,
    dims: Sequence[str],
    where: str,
    params: dict[str, Any],
    scope_where: str,
    scope_params: dict[str, Any],
    scope: OrgScopeFilter | None,
    include_marked: bool,
    groups: ExternalData | None,
    ch: _CHClient,
) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, str]]:
    """`raw_rows` with the measures `input` asks for and their estimated cost, the
    output's measure totals (the rows and totals as they are without `measures`), and
    the names of the sources the rows book to (`_source_names`). The reads run side by
    side: the measures over the summary's own scope (`scope_where`, the fragment `where`
    holds), compute only for the tuples of `raw_rows`. The first read that fails cancels
    the others and raises, so no partial figure is answered."""
    named = _source_names(input, dims, raw_rows, scope)
    if not input.measures:
        return raw_rows, {}, await named
    wanted = set(input.measures)
    computed = "compute" in wanted
    reads: tuple[Coroutine[Any, Any, Any], ...] = (
        usage_measures.storage_by_namespace(input.org, scope_where, scope_params, ch=ch)
        if "storage" in wanted
        else _not_read(),
        _index_memory(input.org, input.namespace, scope)
        if "index_memory" in wanted
        else _not_read(),
        usage_measures.compute_rows(
            where,
            params,
            dims=dims,
            of_rows=raw_rows,
            include_marked=include_marked,
            groups=groups,
            ch=ch,
        )
        if computed
        else _not_read(),
        usage_measures.compute_from(input.from_date, input.to_date, ch=ch)
        if computed
        else _not_read(),
        named,
    )
    storage_by_ns, index_by_ns, compute, compute_from, names = await gather_or_cancel(*reads)
    compute_rows, compute_total = compute if compute is not None else (None, None)
    prices = measures_domain.prices_from(settings)
    days = max(0, (input.to_date - input.from_date).days + 1)
    rows = measures_domain.merge_measures(
        raw_rows,
        dims,
        storage=storage_by_ns,
        index=index_by_ns,
        compute=compute_rows,
        limit=cost_store.SUMMARY_LIMIT,
    )
    for r in rows:
        r["estimated_cost_usd"] = measures_domain.estimated_cost(
            storage_bytes=r.get("storage_bytes"),
            index_bytes=r.get("index_memory_bytes"),
            cpu_s=r.get("compute_cpu_s"),
            days=days,
            prices=prices,
        )
    storage = None if storage_by_ns is None else sum(storage_by_ns.values())
    index = None if index_by_ns is None else sum(index_by_ns.values())
    total_cost = measures_domain.estimated_cost(
        storage_bytes=storage,
        index_bytes=index,
        cpu_s=compute_total,
        days=days,
        prices=prices,
    )
    totals = {
        "total_storage_bytes": storage,
        "total_index_memory_bytes": index,
        "total_compute_cpu_s": compute_total,
        "total_estimated_cost_usd": total_cost,
        # The totals hold every measure read, so a priced one on any row is priced there.
        "estimated": total_cost is not None,
        "compute_from": compute_from,
    }
    return rows, totals, names


async def _source_names(
    input: CostSummaryInput,
    dims: Sequence[str],
    raw_rows: list[dict[str, Any]],
    scope: OrgScopeFilter | None,
) -> dict[str, str]:
    """The names of the sources `raw_rows` book to, grouped by source; {} otherwise."""
    if "source" not in dims:
        return {}
    from server.knowledge.app.source_names import names_of

    return await names_of(
        input.org,
        [str(r.get("source") or "") for r in raw_rows],
        namespace=input.namespace,
        scope=scope,
    )


async def _cache_totals(
    input: CostSummaryInput, where: str, params: dict[str, Any], ch: CHClient
) -> tuple[int, float]:
    """The response cache's totals beside the roll-up, which has no `args`: none when the
    filter leaves memory.ask out."""
    if input.include_cache and input.operation in (None, "memory.ask"):
        return await cost_store.ask_cache_totals(where, params, ch=ch)
    return 0, 0.0


async def _summary_reads(
    input: CostSummaryInput,
    where: str,
    params: dict[str, Any],
    *,
    dims: Sequence[str],
    scan: bool,
    include_marked: bool,
    groups: ExternalData | None,
    ch: CHClient,
) -> tuple[list[dict[str, Any]], dict[str, Any] | None, int, float]:
    """The summary's rows; grouped by identity-provider group, the ungrouped row its totals
    come from (None otherwise); and the response cache's totals beside a roll-up (0 on a
    scan, whose rows carry them)."""
    # The unpriced count derives from each op's model, which for a marked op goes to
    # a platform admin alone: other callers' counts leave marked ops out.
    unpriced_marked = _is_platform_admin()
    summary = cost_store.summary_rows(
        where,
        params,
        dims=dims,
        scan=scan,
        include_cache=input.include_cache,
        include_marked=include_marked,
        unpriced_marked=unpriced_marked,
        groups=groups,
        ch=ch,
    )
    if "idp_group" in dims:
        # A call counts in each of its caller's groups, so the rows overlap: the totals
        # come from one ungrouped read of the same scope, run beside them.
        raw_rows, ungrouped = await gather_or_cancel(
            summary,
            cost_store.summary_rows(
                where,
                params,
                dims=[],
                scan=True,
                include_cache=input.include_cache,
                include_marked=include_marked,
                unpriced_marked=unpriced_marked,
                groups=None,
                ch=ch,
            ),
        )
        return raw_rows, ungrouped[0] if ungrouped else {}, 0, 0.0
    if scan:
        return await summary, None, 0, 0.0
    # The roll-up keeps no cache columns: their statement runs beside it.
    raw_rows, (hits, saved) = await asyncio.gather(summary, _cache_totals(input, where, params, ch))
    return raw_rows, None, hits, saved


@asynccontextmanager
async def _group_table(org: str, dims: Sequence[str]) -> AsyncIterator[ExternalData | None]:
    """The membership table the summary's reads send (`cost_store.scan_table`), read and
    kept in a group read slot until those reads are done, so the slots bound both the
    pooled connections and the tables a process holds. ClickHouse-only takes no slot."""
    if "idp_group" not in dims or not pg.enabled():
        yield None
        return
    async with _group_read_slot(org):
        yield await cost_store.scan_table(org, dims)


def _group_read_slot(org: str) -> AbstractAsyncContextManager[None]:
    """A slot of `cost_group_reads_max_concurrent`. An org may hold half of them (at least
    one), 429 RATE_LIMITED past that; a summary that finds them all busy waits while its op
    budget lasts, then answers 503 OVERLOADED."""
    size = settings.cost_group_reads_max_concurrent
    return org_shared_slot(
        _GROUP_READS_BY_ORG,
        org,
        max(1, size // 2),
        loop_semaphore(_GROUP_READS[size], size),
        "cost.summary idp_group slot",
        org_message=_GROUP_READS_ORG_BUSY,
        org_reason="group_reads_org_busy",
        busy_reason="group_reads_busy",
        wait_s=request_time_left_s("cost.summary"),
    )


async def handle_cost_summary(input: CostSummaryInput) -> CostSummaryOutput:
    ch = get_client()
    user_id = named(input.user_id)

    dim_cols = list(input.group_by)
    # The events-only dimensions are not carried by the MV, nor are the user, class and
    # instance filters: any of them reads loom.agent_events directly (slower but exact).
    needs_events_scan = (
        any(d in _SCAN_DIMS for d in dim_cols)
        or user_id is not None
        or input.traffic_class is not None
        or input.instance_label is not None
    )
    scope: OrgScopeFilter | None = None
    if input.namespace:
        scope_where, scope_params = cost_store.namespace_scope(input.namespace)
    else:
        # Org-wide query: scope to the caller's namespaces unless they're a
        # platform / org admin (the Loom operator). Without this, a regular
        # user lands on the Usage tab and sees the entire org's LLM spend.
        from server.auth.context import resolve_org_scope

        scope = await resolve_org_scope(input.org)
        if not scope.accessible:
            return CostSummaryOutput(
                rows=[],
                total_ops=0,
                total_errors=0,
                total_cost_usd=0.0,
                group_by_values=list(GROUP_BY_VALUES),
            )
        scope_where, scope_params = scope.where, dict(scope.params)
    where, params = cost_store.summary_where(
        input.org,
        input.from_date,
        input.to_date,
        scope_where=scope_where,
        scope_params=scope_params,
        filters={
            "agent": input.agent,
            "operation": input.operation,
            "user_id": user_id,
            "traffic_class": input.traffic_class,
            "instance_label": input.instance_label,
        },
    )
    turn_dim = next((d for d in dim_cols if d in TURN_DIMS), None)
    if turn_dim is not None:
        return await _turn_summary(input, turn_dim, where, params, ch)
    include_marked = _marked_costs_allowed(input)
    if input.measures:
        # In the request's own task, since a sibling read's context ends with it, and before
        # the group read slot's wait, which the shape's budget bounds.
        note_budget_shape("measures")
    # Read once for the request: the summary's scan and the compute read both send it.
    async with _group_table(input.org, dim_cols) as groups:
        raw_rows, whole, cache_hits_total, cache_saved_total = await _summary_reads(
            input,
            where,
            params,
            dims=dim_cols,
            scan=needs_events_scan,
            include_marked=include_marked,
            groups=groups,
            ch=ch,
        )
        raw_rows, measure_totals, names = await _measures_and_names(
            input,
            raw_rows,
            dims=dim_cols,
            where=where,
            params=params,
            scope_where=scope_where,
            scope_params=scope_params,
            scope=scope,
            include_marked=include_marked,
            groups=groups,
            ch=ch,
        )

    # By model, an op of two models counts in both rows' `ops`: the totals count each op
    # once, under its costliest model.
    by_model = "model" in dim_cols
    rows: list[CostSummaryRow] = []
    total_ops = 0
    total_errors = 0
    total_unpriced = 0
    total_cost = 0.0
    for r in raw_rows:
        row = _summary_row(r, scan=needs_events_scan, names=names)
        rows.append(row)
        total_ops += int(r["primary_ops"]) if by_model else row.ops
        total_errors += int(r["primary_errors"]) if by_model else row.errors
        total_unpriced += int(r["primary_unpriced_ops"]) if by_model else row.unpriced_ops
        total_cost += row.cost_usd
        if needs_events_scan:
            cache_hits_total += row.cache_hits
            cache_saved_total += row.cache_saved_usd
    if whole is not None:
        total_ops = int(whole.get("ops") or 0)
        total_errors = int(whole.get("errors") or 0)
        total_unpriced = int(whole.get("unpriced_ops") or 0)
        total_cost = float(whole.get("cost_usd") or 0.0)
        cache_hits_total = int(whole.get("cache_hits") or 0)
        cache_saved_total = float(whole.get("cache_saved_usd") or 0.0)

    return CostSummaryOutput(
        rows=rows,
        total_ops=total_ops,
        total_errors=total_errors,
        total_unpriced_ops=total_unpriced,
        total_cost_usd=total_cost,
        cache_hits=cache_hits_total,
        cache_saved_usd=round(cache_saved_total, 6),
        group_by_values=list(GROUP_BY_VALUES),
        **measure_totals,
    )


async def handle_budget_status(input: BudgetStatusInput) -> BudgetStatusOutput:
    """Compute current 24h spend + effective cap.

    namespace given → per-namespace cap evaluation (the Usage view's budget bar
    and the sidebar's over-cap badge; the worker guards read `budget_snapshot`
    directly, not this op).
    namespace omitted → org-wide rollup (admin visibility into "what's
    this tenant spending across all namespaces").
    """
    ch = get_client()

    from server.core.errors import ValidationError
    from server.observability.budget import budget_snapshot, named_user

    user_id = named_user(input.user_id)
    if user_id and not input.namespace:
        raise ValidationError("namespace is required for a user budget")
    # The unpriced counts derive from each op's model, which for a marked op goes to a
    # platform admin alone: other callers' counts leave marked ops out.
    admin = _is_platform_admin()
    if input.namespace:
        snapshot, unpriced = await asyncio.gather(
            budget_snapshot(input.org, input.namespace, user_id=user_id, for_status=True),
            cost_store.namespace_unpriced_ops_24h(
                input.org, input.namespace, user_id, include_marked=admin, ch=ch
            ),
        )
        cap = snapshot.user_cap if user_id else snapshot.cap
        spent = snapshot.user_spent if user_id else snapshot.spent
        source = snapshot.user_cap_source if user_id else snapshot.cap_source
        disclose_spend = not user_id or admin
        return BudgetStatusOutput(
            namespace=input.namespace,
            user_id=user_id or None,
            namespace_over_cap=(snapshot.cap > 0 and snapshot.spent >= snapshot.cap)
            if user_id
            else None,
            spent_24h_usd=round(spent, 6) if disclose_spend else None,
            cap_usd=round(cap, 4),
            cap_source=source,
            over_cap=(cap > 0 and spent >= cap),
            pct_of_cap=(round(min(1.0, spent / cap), 4) if cap > 0 and disclose_spend else None),
            # `partial` qualifies `over_cap`, which is answered either way.
            partial=unpriced > 0,
            unpriced_ops=unpriced if disclose_spend else None,
        )

    # Org-wide rollup. Same scoping as cost.summary: a regular user
    # without ORG_ADMIN sees only their accessible namespaces; a
    # platform/org admin (the Loom operator) sees everything.
    from server.auth.context import resolve_org_scope

    org_scope = await resolve_org_scope(input.org)
    if not org_scope.accessible:
        return BudgetStatusOutput(
            namespace="",
            spent_24h_usd=0.0,
            cap_usd=0.0,
            cap_source="org",
            over_cap=False,
            pct_of_cap=None,
            namespaces_with_spend=0,
        )
    scope_params = dict(org_scope.params)
    # The count runs beside the spend read: folded into its scan, a filter on either
    # column costs more than both statements together.
    (spent, ns_count), unpriced = await asyncio.gather(
        cost_store.org_spend_24h(input.org, org_scope.where, scope_params, ch=ch),
        cost_store.org_unpriced_ops_24h(
            input.org, org_scope.where, scope_params, include_marked=admin, ch=ch
        ),
    )
    return BudgetStatusOutput(
        namespace="",
        spent_24h_usd=round(spent, 6),
        cap_usd=0.0,
        cap_source="org",
        over_cap=False,
        pct_of_cap=None,
        namespaces_with_spend=ns_count,
        partial=unpriced > 0,
        unpriced_ops=unpriced,
    )


def _parse_turn_at(text: str) -> datetime | None:
    """A turn's ISO-8601 time in UTC, or None when it has none, does not parse,
    or its offset takes it before year 1 or after 9999."""
    try:
        parsed = datetime.fromisoformat(text)
        return (parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)).astimezone(UTC)
    except (ValueError, OverflowError):
        return None


async def handle_cost_record_turns(input: CostRecordTurnsInput) -> CostRecordTurnsOutput:
    """Price each turn from the shared table and write the ledger rows.
    Best-effort write: a CH failure records nothing rather than raising —
    the hook that calls this has already finished the user's turn."""
    from server.observability.cost_accumulator import is_priced, turn_cost_usd

    rows: list[list[Any]] = []
    unpriced: list[str] = []
    priced_n = 0
    total = 0.0
    now = datetime.now(UTC)
    ahead = reasoning_dropped = 0
    parsed = [_parse_turn_at(t.turn_at) for t in input.turns]
    # A turn sent without a time keeps the one it is recorded with, so a
    # replay lands in the same run.
    undated = [t.message_id for t, at in zip(input.turns, parsed, strict=True) if at is None]
    recorded: dict[str, datetime] = {}
    if undated:
        try:
            recorded = await cost_store.recorded_turn_times(
                input.org, input.namespace, input.session_id, undated, ch=get_client()
            )
        except Exception:  # a failed lookup dates the turns now; the turn still records
            log.warning(
                "cost.record_turns: turn time lookup failed; undated turns dated now", exc_info=True
            )
    for t, turn_at in zip(input.turns, parsed, strict=True):
        cost = turn_cost_usd(
            t.model,
            input_tokens=t.input_tokens,
            output_tokens=t.output_tokens,
            cache_read_tokens=t.cache_read_tokens,
            cache_creation_5m_tokens=t.cache_creation_5m_tokens,
            cache_creation_1h_tokens=t.cache_creation_1h_tokens,
        )
        priced = is_priced(t.model)
        if priced:
            priced_n += 1
            total += cost
        elif t.model not in unpriced:
            unpriced.append(t.model)
        if turn_at is None:
            turn_at = recorded.get(t.message_id, now)
        elif turn_at > now + _AHEAD_SLACK:
            # Kept as sent, so a replay lands in the same run; a client clock
            # running ahead is reported instead.
            ahead += 1
        # Reasoning is a share of the output: a larger count is dropped, never the turn.
        reasoning = t.reasoning_tokens
        if reasoning > t.output_tokens:
            reasoning = 0
            reasoning_dropped += 1
        rows.append(
            [
                input.org,
                input.namespace,
                input.agent or "-",
                input.user_id or "-",
                input.session_id,
                t.message_id,
                input.consumer,
                t.model,
                t.input_tokens,
                t.cache_read_tokens,
                t.cache_creation_5m_tokens,
                t.cache_creation_1h_tokens,
                t.output_tokens,
                round(cost if priced else 0.0, 6),
                priced,
                turn_at,  # aware UTC: the driver reads a naive one as local
                t.prompt_id,
                reasoning,
            ]
        )
    try:
        await cost_store.insert_turn_usage(rows, ch=get_client())
    except Exception:  # noqa: BLE001 — a spend ledger must never fail the turn
        return CostRecordTurnsOutput(recorded=0, priced=0, unpriced_models=unpriced, cost_usd=0.0)
    return CostRecordTurnsOutput(
        recorded=len(rows),
        priced=priced_n,
        unpriced_models=unpriced,
        cost_usd=round(total, 6),
        turns_dated_ahead=ahead,
        reasoning_dropped=reasoning_dropped,
    )


async def handle_cost_agent_summary(input: CostAgentSummaryInput) -> CostAgentSummaryOutput:
    """Rollup of loom.agent_turn_usage (FINAL — the ledger is a
    ReplacingMergeTree keyed on session + message). Same org scoping as
    cost.summary: an org-wide call sees only the caller's namespaces unless
    they are an operator."""

    dims = list(input.group_by)
    scope_where = ""
    scope_params: dict[str, Any] = {}
    if not input.namespace:
        from server.auth.context import resolve_org_scope

        scope = await resolve_org_scope(input.org)
        if not scope.accessible:
            return CostAgentSummaryOutput(
                rows=[], total_turns=0, total_sessions=0, total_cost_usd=0.0, unpriced_turns=0
            )
        scope_where, scope_params = scope.where, dict(scope.params)
    raw = await cost_store.agent_summary_rows(
        input.org,
        input.from_date,
        input.to_date,
        dims=dims,
        namespace=input.namespace,
        scope_where=scope_where,
        scope_params=scope_params,
        agent=input.agent,
        consumer=input.consumer,
        ch=get_client(),
    )
    rows: list[CostAgentSummaryRow] = []
    total_turns = unpriced = sessions_seen = 0
    total_cost = 0.0
    for r in raw:
        row = CostAgentSummaryRow(
            namespace=r.get("namespace") if "namespace" in dims else None,
            agent=r.get("agent") if "agent" in dims else None,
            day=r.get("day") if "day" in dims else None,
            model=r.get("model") if "model" in dims else None,
            consumer=r.get("consumer") if "consumer" in dims else None,
            session_id=r.get("session_id") if "session_id" in dims else None,
            prompt_id=r.get("turn_prompt") if "prompt_id" in dims else None,
            turns=int(r.get("turns") or 0),
            sessions=int(r.get("sessions") or 0),
            input_tokens=int(r.get("input_tokens") or 0),
            cache_read_tokens=int(r.get("cache_read_tokens") or 0),
            cache_write_tokens=int(r.get("cache_write_tokens") or 0),
            output_tokens=int(r.get("output_tokens") or 0),
            reasoning_tokens=int(r.get("reasoning_tokens") or 0),
            cost_usd=round(float(r.get("cost_usd") or 0.0), 6),
            unpriced_turns=int(r.get("unpriced_turns") or 0),
        )
        rows.append(row)
        total_turns += row.turns
        total_cost += row.cost_usd
        unpriced += row.unpriced_turns
        if "session_id" in dims:
            sessions_seen += row.sessions
        else:
            sessions_seen = max(sessions_seen, row.sessions)
    return CostAgentSummaryOutput(
        rows=rows,
        total_turns=total_turns,
        total_sessions=sessions_seen,
        total_cost_usd=round(total_cost, 6),
        unpriced_turns=unpriced,
    )
