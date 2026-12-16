"""The curator's scheduled pass and its stored requests for opinions: once a cadence,
in each namespace whose mode is not `off`, count what `curator.status` reports, store
the namespace's finding counts and record the pass as one run ledger row; in `assist`
mode, also ask a model whether each pending proposal fits the namespace's guide, decide
which of the questions people keep asking, and of the namespace's open
missing-knowledge reports, a shared document could answer, draft an
answer to those as candidates for an administrator's review, and prepare a correction
plan for a reported fact that a shared document contradicts; and at every tick, before
its passes, serve the requests for a model's opinion on chosen proposals that wait in
the ledger.

A request is a run ledger row under an id range of its own, which no read of passes
takes. A tick takes the oldest queued request of a namespace under the namespace's
lease, runs the model step for the proposals the row names, under the gates and the
cost cap of a pass, and closes the row with the opinions. It closes a request no worker
took in time, or whose worker stopped, without a call. What is open, who took it and
when are the row and the lease.

The row says when the pass ran, how it ended and what it counted. A pass changes no
fact. It runs the namespace's usage report, integrity report and worklist and stores
the count of each rule, one row a namespace and UTC day, once every live replica has
the migration that adds that table; it stores no finding. In `assist` mode its row
also holds the model's answers (`curator_opinions`) and
a count of the pass's questions by what was found of each (`curator_questions`,
`curator_drafts`) and a count of its reported facts by how the correction step ended
each (`curator_corrections`); in any other mode it calls no model. A tick does nothing until every
live replica has the migration that adds the mode. It then takes the namespaces whose
newest pass started
more than the cadence ago, and those set to `assist` whose newest pass ran in another
mode, the longest without one first, and runs one pass after another, each under its
namespace's lease. What is due is read from the ledger and the registry, so a restarted
worker keeps no state of its own (docs/architecture/curator.md)."""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from datetime import datetime
from itertools import groupby
from typing import Any

from server.core import org_quota, org_registry
from server.core.ch import sequential_reads, set_query_tag
from server.core.datetimes import naive_utc_now
from server.core.leases import LeaseBusy, cluster_lease
from server.identity.app import restricted_access
from server.knowledge.app import gaps
from server.memory.app import (
    curator_corrections,
    curator_drafts,
    curator_opinions,
    curator_questions,
    curator_status,
    finding_counts,
)
from server.memory.app import curator_gates as gates
from server.memory.domain import curator as codes
from server.memory.domain.finding_counts import Counts
from server.memory.store import curator as store
from server.memory.store import finding_counts as counts_store
from server.settings import settings
from server.tasks.app import run
from server.tasks.domain.session_runs import pass_started_s, request_filed_s
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)

WORKER = "curator"
# not a setting: bounds the selection read; a tick that reaches it notes a failure
_OPTED_IN_CAP = 5000
# Namespaces whose passes one statement reads, and the rows it asks for each of them: a
# namespace has one pass a cadence, and one more for each pass that was abandoned.
_NAMESPACES_A_READ = 200  # not a setting: a page; any size reads the same passes
_ROWS_A_NAMESPACE = 4  # not a setting: a read it cuts is repeated a namespace at a time
# The cadences of passes the dueness read looks back over. A namespace with no pass in
# them sorts with those that never had one.
_LOOKBACK_CADENCES = 2


@dataclass(frozen=True, slots=True)
class _Due:
    """A namespace whose pass is due, as the selection read it."""

    org: str
    namespace: str
    # The word its registry row holds.
    mode: str
    # The id and status of its newest pass since `lower`; both '' for none.
    newest: tuple[str, str]
    # The epoch second the passes were read back to.
    lower: int

    @property
    def last_s(self) -> int:
        """When its newest pass started, 0 for none."""
        return pass_started_s(self.newest[0]) if self.newest[0] else 0


async def run_pass() -> dict[str, int]:
    """One tick: the requests for opinions that wait, then a pass in each namespace
    that is due, the longest without one first. None starts later than
    `TICK_START_SECONDS` into the tick; the rest wait for the next. A namespace whose
    request or pass fails is noted and the tick goes on."""
    set_query_tag(f"worker.{WORKER}")
    with record_pass(WORKER) as rec:
        done = rec.outcome = await _tick()
    return done


async def _tick() -> dict[str, int]:
    began = time.monotonic()
    done = {
        "due": 0,
        "passes": 0,
        "skipped": 0,
        "busy": 0,
        "failed": 0,
        "requests": 0,
        "requests_closed": 0,
    }
    if not await gates.fleet_ready():
        return done
    refused = await org_registry.work_refused()
    if refused is None:  # a shut cell gate: nothing may be taken
        return done
    opted = await store.opted_in(limit=_OPTED_IN_CAP + 1, refused=refused)
    if len(opted) > _OPTED_IN_CAP:
        over = RuntimeError(f"more than {_OPTED_IN_CAP} namespaces set a curator mode")
        pass_context.note_failure(over, "selection")
        opted = opted[:_OPTED_IN_CAP]
    if not opted:
        return done
    # The read leaves out only suspended orgs. In a process that holds the map, this
    # also refuses a deleted org's leftover rows and an org suspended since the read.
    opted = [r for r in opted if org_registry.takes_work(r["org"], refused)]
    await _serve_requests(opted, began, done)
    due = await _due(opted, int(time.time()))
    done["due"] = len(due)
    # Read once a tick: a pass stores its finding counts only on a fleet at their table.
    counts_ready = bool(due) and await gates.counts_ready()
    for d in due:
        pass_context.check_stop()
        if time.monotonic() - began > codes.TICK_START_SECONDS:
            break
        try:
            done["passes" if await _pass(d, counts_ready) else "skipped"] += 1
        except LeaseBusy:
            done["busy"] += 1  # another replica's tick is in the namespace
        except Exception as e:  # noqa: BLE001 — one namespace's pass must not stop the others
            done["failed"] += 1
            log.warning("curator: pass failed in %s/%s: %s", d.org, d.namespace, e)
            pass_context.note_failure(e, "pass")
    return done


async def _serve_requests(opted: list[dict[str, str]], began: float, done: dict[str, int]) -> None:
    """Serve the requests for opinions that wait in the namespaces among `opted`, one a
    namespace, before the tick's passes, and count into `done` the requests served and
    those closed without a call. None starts later than `TICK_START_SECONDS` into the
    tick. A namespace whose request fails is noted and the tick goes on."""
    for org, namespace in await _waiting(opted):
        pass_context.check_stop()
        if time.monotonic() - began > codes.TICK_START_SECONDS:
            break
        try:
            served, closed = await _request(org, namespace)
            done["requests"] += served
            done["requests_closed"] += closed
        except LeaseBusy:
            done["busy"] += 1  # its holder serves the request, or the next tick does
        except Exception as e:  # noqa: BLE001 — one namespace's request must not stop the others
            done["failed"] += 1
            log.warning("curator: request failed in %s/%s: %s", org, namespace, type(e).__name__)
            pass_context.note_failure(e, "request")


async def _waiting(opted: list[dict[str, str]]) -> list[tuple[str, str]]:
    """The namespaces among `opted` (by org and name) that hold an `active` request
    row among their newest `REQUEST_ROWS_A_TICK` of the last `REQUEST_TICK_BACK_SECONDS`,
    the one whose oldest such request was filed first going first."""
    oldest: dict[tuple[str, str], int] = {}
    lower = int(time.time()) - codes.REQUEST_TICK_BACK_SECONDS
    for org, rows in groupby(opted, key=lambda r: r["org"]):
        names = sorted(r["namespace"] for r in rows)
        for at in range(0, len(names), _NAMESPACES_A_READ):
            page = names[at : at + _NAMESPACES_A_READ]
            for row in await run.request_rows(org, page, lower, codes.REQUEST_ROWS_A_TICK):
                if str(row["status"]) == "active":
                    # Newest first: the last active row of a namespace is its oldest.
                    oldest[org, str(row["namespace"])] = request_filed_s(str(row["run_id"]))
    return sorted(oldest, key=lambda at: (oldest[at], *at))


async def _request(org: str, namespace: str) -> tuple[int, int]:
    """The namespace's open requests, under its lease: the requests served, 0 or 1,
    and those closed without a call. A row that reads `expired` or `abandoned` is
    closed as that; one that reads `running` is left to its taker; of the `queued`
    ones the oldest is taken. A namespace that may not be read is left alone, so its
    request reads `expired` in time. `LeaseBusy` when another holder keeps the lease."""
    served = await gates.served(org, namespace)
    if not served:
        return 0, 0
    async with cluster_lease(f"curator:{org}:{namespace}", ttl_s=codes.PASS_SECONDS):
        # As of every write that landed: a request another replica just took is seen.
        now_s, closed = int(time.time()), 0
        with sequential_reads():
            mode = await store.pass_mode(org, namespace)
            rows = await run.request_rows(
                org, [namespace], now_s - codes.REQUEST_TICK_BACK_SECONDS, codes.REQUEST_ROWS_A_TICK
            )
        queued: tuple[Any, codes.RequestFacts] | None = None
        for row in rows:  # newest first: the last queued row is the oldest
            if str(row["status"]) != "active":
                continue
            facts = codes.request_facts(run.pass_metadata(row))
            state = codes.request_state(
                status="active",
                outcome="",
                filed_s=request_filed_s(str(row["run_id"])),
                taken_s=facts.taken_s,
                now_s=now_s,
            )
            if state == codes.REQUEST_QUEUED:
                queued = row, facts
            elif state != codes.REQUEST_RUNNING:
                await run.close_request(row, failed=True, metadata=_closed(facts, state, None))
                closed += 1
        if queued is None:
            return 0, closed
        row, facts = queued
        if mode != codes.MODE_ASSIST:
            # The namespace's consent to model calls was withdrawn since the request.
            stored = _closed(facts, codes.REQUEST_MODE_CHANGED, None)
            await run.close_request(row, failed=False, metadata=stored)
            return 0, closed + 1
        if served == gates.RESTRICTED:
            await restricted_access.note_worker_access(WORKER, org=org, namespace=namespace)
        await _taken_request(org, namespace, row, facts)
    return 1, closed


async def _taken_request(org: str, namespace: str, row: Any, facts: codes.RequestFacts) -> None:
    """Take the request row, run the model step for the proposals it names and close
    the row with what the step did. A step that raises closes the row as abandoned and
    raises. A worker stopped by the supervisor or by a lost lease writes nothing more:
    the row stays `active` and taken, and a later tick closes it. No opinion is stored
    before the closing write."""
    began = time.monotonic()
    row = await run.take_request(row, int(time.time()))
    facts = codes.request_facts(run.pass_metadata(row))
    try:
        work = await curator_opinions.run_step(org, namespace, began, chosen=facts.ids)
        # An erasure that reaches the namespace may have deleted a proposal the step
        # names.
        filed_s = request_filed_s(str(row["run_id"]))
        if await gaps.erasure_since(org, namespace, filed_s, set()):
            work.opinions, work.unanswered = [], []
    except Exception:
        stored = _closed(facts, codes.REQUEST_ABANDONED, None)
        await run.close_request(row, failed=True, metadata=stored)
        raise
    outcome = codes.REQUEST_MODE_CHANGED if work.mode_changed else codes.REQUEST_DONE
    await run.close_request(row, failed=False, metadata=_closed(facts, outcome, work))


def _closed(
    facts: codes.RequestFacts, outcome: str, work: curator_opinions.ModelWork | None
) -> dict[str, Any]:
    """What a closed request row says of its request: counts, codes and the opinions,
    as a pass row holds its model step, and no id list. `work` is None for a request
    closed without a model step."""
    work = work or curator_opinions.ModelWork()
    return {
        "asked": facts.asked,
        "taken_s": facts.taken_s,
        "outcome": outcome,
        "priced": not work.unpriced,
    } | work.metadata()


def _is_due(newest: Any, now_s: int, cadence_s: int, mode: str) -> bool:
    """Whether a namespace whose registry row holds `mode` and whose newest pass row is
    `newest` (None for none) is due. A pass still `active` is due once it is old enough
    to be closed as abandoned, since no live pass is that old. One closed as abandoned
    is due whatever its age: the pass that was to follow the close wrote no row. So is
    a closed pass that ran in another mode in a namespace set to `assist`: the mode was
    set since, and no pass has asked a model. A pass that ran as `assist` says so
    however it ended, so the mode makes no namespace due twice."""
    if newest is None:
        return True
    age = now_s - pass_started_s(str(newest["run_id"]))
    if str(newest["status"]) == "active":
        return age > codes.PASS_ABANDONED_SECONDS
    ran_as, outcome, _ = codes.pass_facts(run.pass_metadata(newest))
    if outcome == codes.OUTCOME_ABANDONED:
        return True
    if mode == codes.MODE_ASSIST and ran_as != codes.MODE_ASSIST:
        return True
    return age > cadence_s


def _key(newest: Any) -> tuple[str, str]:
    return (str(newest["run_id"]), str(newest["status"])) if newest is not None else ("", "")


async def _newest_passes(org: str, namespaces: list[str], lower: int) -> dict[str, Any]:
    """The newest pass row since `lower` of each of `namespaces` that has one."""
    limit = _ROWS_A_NAMESPACE * len(namespaces)
    rows = await run.pass_rows(org, namespaces, lower, limit)
    newest: dict[str, Any] = {}
    for row in rows:  # newest first
        newest.setdefault(str(row["namespace"]), row)
    if len(rows) == limit:
        # The read was cut, so a namespace it does not show may still have a pass.
        for name in [n for n in namespaces if n not in newest]:
            for row in await run.pass_rows(org, [name], lower, 1):
                newest[name] = row
    return newest


async def _due(opted: list[dict[str, str]], now_s: int) -> list[_Due]:
    """The namespaces among `opted` (by org and name) whose pass is due, the longest
    without one first: those with no pass in the lookback, then by the start of the
    newest. A namespace set to `assist` whose newest pass ran in another mode is among
    them."""
    cadence_s = int(settings.curator_cadence_seconds)
    lower = now_s - _LOOKBACK_CADENCES * cadence_s
    due: list[_Due] = []
    for org, rows in groupby(opted, key=lambda r: r["org"]):
        modes = {r["namespace"]: r["mode"] for r in rows}
        names = sorted(modes)
        for at in range(0, len(names), _NAMESPACES_A_READ):
            page = names[at : at + _NAMESPACES_A_READ]
            newest = await _newest_passes(org, page, lower)
            due += [
                _Due(org, name, modes[name], _key(newest.get(name)), lower)
                for name in page
                if _is_due(newest.get(name), now_s, cadence_s, modes[name])
            ]
    return sorted(due, key=lambda d: (d.last_s, d.org, d.namespace))


async def _pass(due: _Due, counts_ready: bool) -> bool:
    """One namespace's pass, under its lease: False when it wrote no pass row, because
    the namespace may not be read or is no longer as the selection read it. `LeaseBusy`
    when another holder keeps the lease. `counts_ready`: the fleet is at the migration
    of the finding counts' table."""
    org, namespace = due.org, due.namespace
    served = await gates.served(org, namespace)
    if not served:
        return False
    async with cluster_lease(f"curator:{org}:{namespace}", ttl_s=codes.PASS_SECONDS):
        # As of every write that landed: a pass another replica just closed is seen.
        with sequential_reads():
            mode = await store.pass_mode(org, namespace)
            # The newest pass of any age: a dead pass's row can be older than the
            # selection's lookback.
            rows = await run.pass_rows(org, [namespace], 0, 1)
        newest = rows[0] if rows else None
        # To the selection, a pass that started before its lookback was no pass.
        in_lookback = newest is not None and pass_started_s(str(newest["run_id"])) >= due.lower
        if mode != due.mode or _key(newest if in_lookback else None) != due.newest:
            return False
        now_s = int(time.time())
        if newest is not None and str(newest["status"]) == "active":
            # Due and still active: older than any live pass. This tick holds the lease
            # its writer would hold, so the row is closed and the pass runs again.
            dead_mode = codes.pass_facts(run.pass_metadata(newest))[0] or codes.MODE_FINDINGS
            await run.close_pass(
                newest,
                failed=True,
                metadata=_metadata(codes.OUTCOME_ABANDONED, {}, {}, None, mode=dead_mode),
            )
        if served == gates.RESTRICTED:
            await restricted_access.note_worker_access(WORKER, org=org, namespace=namespace)
        # A second later than the newest row at the least: a pass never writes onto an id.
        started_s = max(now_s, due.last_s + 1)
        # A mode this build does not know runs as `findings`.
        ran_as = codes.MODE_ASSIST if mode == codes.MODE_ASSIST else codes.MODE_FINDINGS
        await _recorded_pass(org, namespace, ran_as, started_s, counts_ready)
    return True


async def _memory_room(org: str) -> bool:
    """Whether the org may take a new memory: a drafted answer becomes one once accepted,
    so an org at its memories limit spends no draft call and its questions stay
    draftable for a later pass."""
    room = await org_quota.room(org, org_quota.MEMORIES)
    return room is None or room > 0


async def _recorded_pass(
    org: str, namespace: str, mode: str, started_s: int, counts_ready: bool
) -> None:
    """Open the pass row, count the sections, run the namespace's reports and close the
    row with how the pass ended. An `assist` pass that counted every section then runs
    the model step and, when that left the mode as it was, the question walk, the
    draft step and the correction step; its row says what each did. With
    `counts_ready`, a pass that ended `ok` or at its time bound stores its finding
    counts before it closes its row. A pass
    stopped by the supervisor or by a lost lease writes nothing more: its row stays
    `active` and a later tick closes it as abandoned."""
    began = time.monotonic()
    row = await run.open_pass(org, namespace, started_s, _metadata("", {}, {}, None, mode=mode))
    counts: dict[str, int] = {}
    unavailable: dict[str, str] = {}
    # None for a pass with no model step.
    work = curator_opinions.ModelWork() if mode == codes.MODE_ASSIST else None
    # None for a pass that decided no repeated question.
    walked: curator_questions.Walk | None = None
    # None for a pass that ran no report.
    found: _Found | None = None
    # None for a pass whose correction step did not run.
    corrected: curator_corrections.CorrectionWork | None = None
    try:
        outcome = await _count(org, namespace, began, counts, unavailable)
        if counts_ready and outcome == codes.OUTCOME_OK:
            outcome, found = await _findings(org, namespace, began)
        if work is not None and outcome == codes.OUTCOME_OK:
            work = await curator_opinions.run_step(org, namespace, began)
            if work.mode_changed:
                outcome = codes.OUTCOME_MODE_CHANGED
        if work is not None and outcome == codes.OUTCOME_OK:
            walked = await _walk(org, namespace, began)
            outcome = (walked.ended if walked else "") or outcome
        if (
            work is not None
            and walked is not None
            and outcome == codes.OUTCOME_OK
            and await _memory_room(org)
        ):
            await _draft(org, namespace, began, started_s, walked, work)
            if work.mode_changed:
                outcome = codes.OUTCOME_MODE_CHANGED
        if work is not None and outcome == codes.OUTCOME_OK:
            corrected = await _correct(org, namespace, began, started_s, work)
            if work.mode_changed:
                outcome = codes.OUTCOME_MODE_CHANGED
        # An erasure that reaches the namespace may have deleted what was counted, a
        # proposal the model step names, a question the walk decided, or a fact or a
        # report the correction step counted.
        if await gaps.erasure_since(org, namespace, started_s, set()):
            outcome, counts, unavailable, walked = codes.OUTCOME_ERASURE, {}, {}, None
            corrected = None
            if work is not None:
                work.opinions, work.unanswered = [], []
    except Exception:
        await run.close_pass(
            row, failed=True, metadata=_metadata(codes.OUTCOME_ERROR, {}, {}, began, mode=mode)
        )
        raise
    # Only a pass that ended `ok` or at its time bound: an erasure may have deleted what
    # the reports counted, and a mode set to `off` withdraws the namespace's consent.
    kept = (
        counts_ready
        and outcome in (codes.OUTCOME_OK, codes.OUTCOME_TIME_BOUND)
        and await _store_counts(org, namespace, started_s, found)
    )
    stored = _metadata(outcome, counts, unavailable, began, mode=mode, findings_stored=kept)
    stored |= (work.metadata() if work else {}) | (walked.metadata() if walked else {})
    stored |= corrected.metadata() if corrected else {}
    await run.close_pass(row, failed=False, metadata=stored)


# When a pass started its reports, and what they counted.
_Found = tuple[datetime, Counts]


async def _findings(org: str, namespace: str, began: float) -> tuple[str, _Found | None]:
    """The finding counts of a pass that counted every section, with how the pass goes
    on: `mode_changed` when the namespace's mode no longer lets it read. A pass
    `FINDINGS_START_SECONDS` old runs no report, so the later steps keep their time."""
    pass_context.check_stop()
    if time.monotonic() - began >= codes.FINDINGS_START_SECONDS:
        return codes.OUTCOME_OK, None
    if not await gates.mode_on(org, namespace):
        return codes.OUTCOME_MODE_CHANGED, None
    started = naive_utc_now()
    counted = await finding_counts.reports(org, namespace)
    # The reports take up to REPORT_SECONDS, and no later pass replaces the day's row of
    # a namespace whose mode is `off`.
    if not await gates.mode_on(org, namespace):
        return codes.OUTCOME_MODE_CHANGED, None
    return codes.OUTCOME_OK, (started, counted)


async def _store_counts(org: str, namespace: str, started_s: int, found: _Found | None) -> bool:
    """Write the pass's finding counts and answer whether the row was stored. A pass
    that ran no report stores every report as skipped, so its day reads as incomplete
    and not as missing."""
    computed_at, counted = found or (naive_utc_now(), finding_counts.fold(None, None, None, None))
    try:
        await counts_store.store(org, namespace, started_s, computed_at, counted)
    except Exception as e:  # noqa: BLE001 — a failed insert of the counts must not lose the pass row
        log.warning(
            "curator: finding counts not stored in %s/%s: %s", org, namespace, type(e).__name__
        )
        pass_context.note_failure(e, "findings")
        return False
    return True


async def _walk(org: str, namespace: str, began: float) -> curator_questions.Walk | None:
    """The question walk of an `assist` pass that counted every section and finished
    its model step. None for a walk that did not run or raised: the failure is noted,
    the pass keeps its counts and opinions, and its row counts no question."""
    try:
        return await curator_questions.walk(org, namespace, began)
    except Exception as e:  # noqa: BLE001 — a failed walk must not lose the counts and opinions
        log.warning("curator: question walk failed in %s/%s: %s", org, namespace, type(e).__name__)
        pass_context.note_failure(e, "questions")
        return None


async def _draft(
    org: str,
    namespace: str,
    began: float,
    started_s: int,
    walked: curator_questions.Walk,
    work: curator_opinions.ModelWork,
) -> None:
    """The draft step of an `assist` pass whose walk decided every question. A step
    that raises is noted, and the pass keeps its counts, its opinions and what the step
    had left on `walked` until then."""
    try:
        await curator_drafts.run_step(org, namespace, began, started_s, walked, work)
    except Exception as e:  # noqa: BLE001 — a failed draft step must not lose the pass's row
        log.warning("curator: draft step failed in %s/%s: %s", org, namespace, type(e).__name__)
        pass_context.note_failure(e, "drafts")


async def _correct(
    org: str, namespace: str, began: float, started_s: int, work: curator_opinions.ModelWork
) -> curator_corrections.CorrectionWork | None:
    """The correction step of an `assist` pass. None for a step that raised: the
    failure is noted, and the pass keeps its counts, its opinions and its questions."""
    try:
        return await curator_corrections.run_step(org, namespace, began, started_s, work)
    except Exception as e:  # noqa: BLE001 — a failed correction step must not lose the pass's row
        log.warning(
            "curator: correction step failed in %s/%s: %s", org, namespace, type(e).__name__
        )
        pass_context.note_failure(e, "corrections")
        return None


async def _count(
    org: str, namespace: str, began: float, counts: dict[str, int], unavailable: dict[str, str]
) -> str:
    """Count the sections step by step into `counts`, or into `unavailable` the code of
    one that cannot be computed, and answer how the pass ended. Before each step the
    pass checks its time bound and that the namespace's mode still lets it read."""
    for sections in codes.PASS_STEPS:
        pass_context.check_stop()
        if time.monotonic() - began >= codes.PASS_SECONDS:
            return codes.OUTCOME_TIME_BOUND
        if not await gates.mode_on(org, namespace):
            return codes.OUTCOME_MODE_CHANGED
        counted = await curator_status.count_sections(
            org, namespace, sections, codes.PASS_SECTION_LIMIT
        )
        for section, (count, code) in counted.items():
            if code:
                unavailable[section] = code
            else:
                counts[section] = count
    return codes.OUTCOME_OK


def _metadata(
    outcome: str,
    counts: dict[str, int],
    unavailable: dict[str, str],
    began: float | None,
    *,
    mode: str = codes.MODE_FINDINGS,
    findings_stored: bool = False,
) -> dict[str, Any]:
    """What a pass row says of its pass: counts and codes, never a key, a value or a
    question. `outcome` is '' while the pass runs. `began` is the monotonic start of a
    pass this process ran; an abandoned pass has no measured time. `mode` is the mode
    the pass ran in. `findings_stored`: the pass stored its finding counts; the row
    holds none of them, since a viewer reads it and the counts include kinds only an
    admin lists."""
    return {
        "mode": mode,
        "outcome": outcome,
        "counts": counts,
        "unavailable": unavailable,
        "duration_ms": 0 if began is None else int((time.monotonic() - began) * 1000),
        "findings_stored": findings_stored,
    }


__all__ = ["run_pass"]
