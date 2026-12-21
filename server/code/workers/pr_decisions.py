"""Read-back: the decisions merged PR descriptions state, written as undecided decisions
on the repository's trunk.

The PR history pass queues each PR merged into a trunk whose read-back is on
(`loom.code_pr_decision_reads`, `server.code.app.pr_decision_queue`); this worker reads
the queue, trunk by trunk under the trunk's lease, oldest merge first, through the
decision extractor's PR profile (`pr_decision_extract.extract_pr`). Per trunk and pass
it starts at most `PER_PASS` reads, failed ones included; per UTC day it reads at most
`code_pr_decisions_max_per_day` PRs, and within a pass a failed read counts against that
too. It stops at the namespace's daily cost cap and while no model is configured. A PR that
waits for one of those, or for read-back turned back on, stays queued for `RETRY_DAYS`,
then is skipped with that reason. A read that fails, raises or leaves a lineage edge
unwritten counts an attempt and waits a backoff doubling from `RETRY_BASE_S` to
`RETRY_MAX_S` (filtered in `due`), while the PRs after it are read; after `RETRY_DAYS`
it is skipped `retries_over`. Only the newest body a PR holds in the queue is read; an
older one is skipped `replaced`. A body too short to read is skipped `too_short` with no
model call, unless read-back read an earlier body of the PR or tried to: then it is read,
so the decisions that body stated and this one does not are retired. Every row read or
skipped is marked with its title, body and block claims blanked, so no PR text outlives
its read.
"""

from __future__ import annotations

import logging
import time
from collections import Counter
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

from server.code.app import pr_decisions_state
from server.code.app.index import erasing
from server.code.app.index.pass_budget import PassBudget, cut_key, rotate_to
from server.code.app.index.repo_registry import refresh_db_repos
from server.code.app.repo_scope import trunk_namespace_of
from server.code.domain.event_coverage import display_repo
from server.code.domain.index.repos import configured_repos
from server.code.domain.pr_decisions import READ_BACK_FORGES, PrDecisionsState, WaitReason
from server.code.store.index import pr_decision_reads
from server.code.store.index.pr_decision_reads import BLANK, ReadRow
from server.core import leases, org_registry
from server.core.background import TaskSet
from server.core.ch import get_client, own_write_reads
from server.core.datetimes import naive_utc_now
from server.core.logging_config import log_value
from server.llm import customer
from server.memory.app.decision_extract import PERMANENT_REFUSALS, ExtractReport, finish_writes
from server.memory.app.pr_decision_extract import PrText, extract_pr
from server.memory.domain import decision_extract as dx
from server.memory.domain.lineage import PR_DECISIONS_ACTOR
from server.memory.domain.provenance import pipeline_actor
from server.observability import cost_accumulator
from server.observability.budget import namespace_over_cap
from server.observability.events import get_emitter
from server.settings import settings
from server.workers import pass_context
from server.workers.cost_event import emit_worker_cost_event_for
from server.workers.registry import default_max_pass_seconds
from server.workers.status import log_pass_errors, record_pass, set_worker_identity

log = logging.getLogger("loom.workers.code_pr_decisions")

WORKER: Final = "code_pr_decisions"
OPERATION: Final = "worker.pr_decisions"  # the cost events' operation and the cap's
PER_PASS: Final = 20  # not a setting: reads started per trunk per pass, failed ones included
DUE_READ: Final = 100  # not a setting: queued rows read per trunk per pass; skips call no model
RETRY_DAYS: Final = 7  # not a setting: how long a queued PR waits or is retried
READ_S: Final = 180.0  # not a setting: one PR's model reads; a PR is 1-3 windows
LEASE_TTL_S: Final = 600.0  # not a setting: the takeover wait of a lease the pass renews
# The pass deadline follows from code_pr_decisions_interval_seconds (default_max_pass_seconds).
_BUDGET_FRACTION: Final = 0.75  # not a setting: a share of that deadline
# The server refusals of a retire step's write that every later read gets too: those of a
# candidate's write, and the delete of a locked decision. Any other (a busy pool, a
# timeout) and a provider error (`<key>: failed: <error>`) are of the moment.
_STANDING_RETIRE_CODES: Final = PERMANENT_REFUSALS | {"LOCKED"}
# What a read raises that is no failure of the PR's: a held org's calls, a lost lease.
_NOT_A_FAILURE: Final[tuple[type[BaseException], ...]] = (
    *customer.HOLDS,
    leases.LeaseBusy,
    leases.LeaseLost,
)


@dataclass
class PassResult:
    trunks: int = 0
    prs_read: int = 0
    prs_skipped_too_short: int = 0
    prs_skipped_daily_cap: int = 0
    prs_skipped_cost_cap: int = 0
    prs_skipped_no_model: int = 0
    prs_skipped_switch_off: int = 0
    prs_skipped_replaced: int = 0
    prs_retries_over: int = 0
    decisions_written: int = 0
    decisions_already_in_block: int = 0
    decisions_already_recorded: int = 0
    decisions_revised: int = 0
    decisions_retired: int = 0
    cost_micro_usd: int = 0
    errors: list[str] = field(default_factory=list)
    note: str = ""


async def run_pass() -> PassResult:
    result = PassResult()
    with record_pass(WORKER) as rec:
        await _run(result)
        log_pass_errors(log, WORKER, result.errors)
        counts = {k: v for k, v in asdict(result).items() if isinstance(v, int)}
        rec.outcome = {
            **counts,
            "cost_usd": result.cost_micro_usd / 1_000_000,
            "errors": len(result.errors),
            "note": result.note,
        }
        pass_context.public_counts(**{k: v for k, v in counts.items() if k != "trunks"})
    return result


async def _run(result: PassResult) -> None:
    refused = await org_registry.work_refused()
    if refused is None:
        return  # a shut cell gate takes no trunk
    await refresh_db_repos()
    entries = [
        c
        for c in configured_repos()
        if c.pr_source in READ_BACK_FORGES
        and c.namespace == trunk_namespace_of(c.org, c.namespace)
        and org_registry.takes_work(c.org, refused)
    ]
    switches = await pr_decisions_state.read_states([(c.org, c.namespace) for c in entries])
    # A trunk without a switch row never had read-back on, so it holds no queued row.
    trunks = [c for c in entries if (c.org, c.namespace) in switches]
    if not trunks:
        pass_context.mark_idle()
        return
    budget = _pass_budget()
    # The cursor names a trunk by org and namespace: two orgs may use one namespace.
    ordered = rotate_to(trunks, pass_context.resume_cursor(), key=cut_key)
    for i, cfg in enumerate(ordered):
        pass_context.check_stop()
        if budget.exhausted():
            pass_context.set_cursor(cut_key(cfg))
            result.note = f"budget reached; the next pass starts at {cut_key(cfg)}"
            return
        # A pass cut inside this trunk resumes at the next one.
        pass_context.set_cursor(cut_key(ordered[i + 1] if i + 1 < len(ordered) else trunks[0]))
        try:
            await _trunk(cfg, switches[(cfg.org, cfg.namespace)], budget, result)
        except (leases.LeaseBusy, leases.LeaseLost):
            continue  # another replica reads this trunk
        except customer.SwitchUnread:
            raise  # no org's calls can be judged until the switch is read
        except customer.HOLDS:
            continue  # the org's model calls are held: its PRs wait for the next pass
        except Exception as e:  # noqa: BLE001 — one trunk's failure must not stop the others
            # The type only: a failed mark of a queued row may quote its title and body.
            result.errors.append(f"{cfg.label}: {type(e).__name__}")
            pass_context.note_failure(RuntimeError(type(e).__name__), cfg.namespace)


async def _trunk(
    cfg: Any, switch: PrDecisionsState, budget: PassBudget, result: PassResult
) -> None:
    """One trunk's due PRs, under its lease: each is skipped, left waiting, or read."""
    org, ns = cfg.org, cfg.namespace
    if await erasing.being_erased(org, ns):
        return  # the purge waits for no pass that starts after it
    set_worker_identity(WORKER, org=org, namespace=ns)
    pass_context.set_namespace(ns)
    async with leases.cluster_lease(f"{WORKER}:{org}:{ns}", ttl_s=LEASE_TTL_S) as lease:
        ch = get_client()
        now = naive_utc_now()
        with own_write_reads():  # the marks this worker wrote a moment ago
            due = await pr_decision_reads.due(ch, org, ns, now_ns=time.time_ns(), limit=DUE_READ)
            if not due:
                return
            today = await pr_decision_reads.read_today(
                ch, org, ns, since=now.replace(hour=0, minute=0, second=0, microsecond=0)
            )
        result.trunks += 1
        queue, tried = await _newest_per_pr(ch, org, ns, due, result)
        no_model = not pr_decisions_state.model_ok()
        over_cap = False  # once reached, the cap stays reached for the rest of the pass
        reads = 0  # reads started this pass, failed ones too: each may have called the model
        for row in queue:
            pass_context.check_stop()
            if not lease.held:
                return
            if not switch.read_back:
                await _wait(ch, row, "switch_off", now, result)
                continue
            if row.pr_number not in tried and dx.too_short(
                row.title, row.body, settings.code_pr_decisions_min_chars
            ):
                await pr_decision_reads.mark(ch, row, state="skipped", reason="too_short", **BLANK)
                result.prs_skipped_too_short += 1
                continue
            gap: WaitReason | None = (
                "no_model"
                if no_model
                else "daily_cap"
                if today + reads >= settings.code_pr_decisions_max_per_day
                else None
            )
            if gap is None:
                if reads >= PER_PASS or budget.exhausted():
                    break  # left queued, unmarked, for the next pass
                over_cap = over_cap or await _over_cap(org, ns)
                gap = "cost_cap" if over_cap else None
            if gap is not None:
                await _wait(ch, row, gap, now, result)
                continue
            reads += 1
            await _read_one(cfg, row, lease, result)


async def _newest_per_pr(
    ch: Any, org: str, ns: str, due: list[ReadRow], result: PassResult
) -> tuple[list[ReadRow], set[int]]:
    """The due rows that are their PR's newest body, in `due`'s order, and the PRs of
    `due` one of whose bodies read-back read or tried to (`pr_decision_reads.tried`). The
    newest is decided over every row the table holds for the PR, in any state, by
    (`queued_at`, `requeue`), not over the due rows alone: `due` leaves out a row waiting
    out a backoff and cuts at its LIMIT, so a newer body may be read, waiting or past the
    cut while an older one is due. A due row that is not its PR's newest is skipped
    `replaced`."""
    with own_write_reads():  # a mark this worker wrote a moment ago
        held = await pr_decision_reads.heads(ch, org, ns, [r.pr_number for r in due])
    newest = {n: max(hs, key=lambda h: (h.queued_at, h.requeue)) for n, hs in held.items()}
    tried = {n for n, hs in held.items() if pr_decision_reads.tried(hs)}
    out = []
    for row in due:
        top = newest.get(row.pr_number)
        if top is not None and (top.body_sha256, top.requeue) != (row.body_sha256, row.requeue):
            await pr_decision_reads.mark(ch, row, state="skipped", reason="replaced", **BLANK)
            result.prs_skipped_replaced += 1
            continue
        out.append(row)
    return out, tried


async def _wait(
    ch: Any, row: ReadRow, reason: WaitReason, now: datetime, result: PassResult
) -> None:
    """A PR not read this pass for `reason`, counted under it. Past RETRY_DAYS from its
    queueing it is skipped with that reason; before, it stays queued, and the reason is
    written only when it changed."""
    match reason:
        case "daily_cap":
            result.prs_skipped_daily_cap += 1
        case "cost_cap":
            result.prs_skipped_cost_cap += 1
        case "no_model":
            result.prs_skipped_no_model += 1
        case "switch_off":
            result.prs_skipped_switch_off += 1
    if now - row.queued_at >= timedelta(days=RETRY_DAYS):
        await pr_decision_reads.mark(ch, row, state="skipped", reason=reason, **BLANK)
    elif row.reason != reason:
        await pr_decision_reads.mark(ch, row, reason=reason)


async def _over_cap(org: str, ns: str) -> bool:
    """The namespace's daily cost cap is reached; a cap that cannot be read counts as
    reached. The calls made so far are flushed first, so the read sees them."""
    await get_emitter().flush_now()
    return await namespace_over_cap(org, ns, operation=OPERATION, fail_open=False)


async def _read_one(cfg: Any, row: ReadRow, lease: Any, result: PassResult) -> None:
    """Read one PR and mark it read. A read that failed or raised, its writes included,
    stays queued with an attempt counted and waits its backoff, or past RETRY_DAYS is
    skipped `retries_over`; one the lease or the pass stopped stays queued with nothing
    counted. A held org's calls (`customer.HOLDS`) and a lost lease are raised to the
    trunk's handlers."""
    started = time.monotonic()
    acc = cost_accumulator.begin_op()
    writes = TaskSet()
    report: ExtractReport | None = None
    raised = ""
    try:
        try:
            with (
                customer.for_org(cfg.org, namespace=cfg.namespace),
                pipeline_actor(PR_DECISIONS_ACTOR),
            ):
                report = await extract_pr(
                    cfg.org,
                    cfg.namespace,
                    _pr_text(cfg, row),
                    dry_run=False,
                    may_write=lambda: lease.held and not pass_context.stop_requested(),
                    writes=writes,
                    read_deadline=time.monotonic() + READ_S,
                )
        finally:
            try:
                await finish_writes(writes)  # a cancelled unit bills to this accumulator
            finally:
                result.cost_micro_usd += int(acc.cost_usd * 1_000_000)
                emit_worker_cost_event_for(
                    org=cfg.org, namespace=cfg.namespace, operation=OPERATION, started=started
                )
    except _NOT_A_FAILURE:
        raise
    except Exception as e:  # noqa: BLE001 — one PR's failure must not hold the trunk's queue
        raised = type(e).__name__  # never its message, which may quote the description
    if report is not None and report.held is not None:
        raise report.held  # the org's calls are held: the trunk stops, nothing counted
    if (report is not None and report.write_stopped) or pass_context.stop_requested():
        return  # the lease or the pass ended: the next holder reads it again
    # Any raise fails the read, whether or not the extractor returned a report.
    failed = raised or ("" if report is None else _failure(report))
    if report is None or failed:
        if naive_utc_now() - row.queued_at >= timedelta(days=RETRY_DAYS):
            await pr_decision_reads.mark(
                get_client(),
                row,
                attempts=row.attempts + 1,
                state="skipped",
                reason="retries_over",
                **BLANK,
            )
            result.prs_retries_over += 1
        else:
            await pr_decision_reads.mark(get_client(), row, attempts=row.attempts + 1)
        if raised:
            result.errors.append(f"{cfg.label}#{row.pr_number}: {raised}")
        log.warning(
            "%s: %s#%d not read: %s", WORKER, log_value(cfg.namespace), row.pr_number, failed
        )
        return
    if standing := _standing_refusals(report):
        log.info(
            "%s: %s#%d read; refusals stand: %s",
            WORKER,
            log_value(cfg.namespace),
            row.pr_number,
            "; ".join(standing),
        )
    tally = Counter(r.action for r in report.records)
    await pr_decision_reads.mark(
        get_client(),
        row,
        state="read",
        reason="",
        **BLANK,
        read_at=naive_utc_now(),
        attempts=row.attempts + 1,
        decisions_written=tally["written"],
        decisions_already_in_block=tally["already_in_block"],
    )
    result.prs_read += 1
    result.decisions_written += tally["written"]
    result.decisions_revised += tally["revised"]
    result.decisions_already_in_block += tally["already_in_block"]
    result.decisions_already_recorded += tally["already_recorded"]
    result.decisions_retired += len(report.retired) + len(report.replaced)


def _failure(report: ExtractReport) -> str:
    """Why a read that returned must be read again, or ''. Its error (no window read, a
    model or provider failure), a candidate's or a retire step's read or write that failed
    or was refused for now, or a lineage edge left unwritten, which the retry writes
    before it reads the rows (`_backfill_pr`): nothing else writes a `pr:` edge, and a row
    without one would no longer read as the extractor's. A refusal the next read would
    get too does not hold the PR (`_standing_refusals`)."""
    if report.error:
        return report.error
    if any(not _retire_stands(r) for r in report.refused) or any(
        d.refused and not d.permanent for d in report.dropped
    ):
        return "a read or write failed or was refused"
    return "an edge write failed" if report.edges_unwritten else ""


def _retire_stands(line: str) -> bool:
    """Whether a retire step's `<key>: refused: <code>` line is a refusal every later read
    gets too (`_STANDING_RETIRE_CODES`)."""
    _, sep, code = line.rpartition(": refused: ")
    return bool(sep) and code in _STANDING_RETIRE_CODES


def _standing_refusals(report: ExtractReport) -> list[str]:
    """The refusals of a read that is marked read anyway, each `<key>: refused: <code>`,
    which every later read would get too: a candidate's (a blacklisted outcome) and the
    retire step's (a locked row the server refuses to delete)."""
    return [d.reason for d in report.dropped if d.refused and d.permanent] + [
        r for r in report.refused if _retire_stands(r)
    ]


def _pr_text(cfg: Any, row: ReadRow) -> PrText:
    return PrText(
        repo=display_repo(cfg),
        repo_id=row.repo_id,
        number=row.pr_number,
        title=row.title,
        body=row.body,
        files=row.files,
        merged_at=row.merged_at,
        author_association=row.author_association,
        forge=row.forge,
        block_claims=row.block_claims,
    )


def _pass_budget() -> PassBudget:
    """Stop starting PRs at three quarters of the supervisor's deadline, so a pass ends
    cleanly with its cursor instead of being cancelled mid-read."""
    started = time.monotonic()
    deadline = default_max_pass_seconds(settings.code_pr_decisions_interval_seconds)
    return PassBudget(started, started + deadline * _BUDGET_FRACTION)
