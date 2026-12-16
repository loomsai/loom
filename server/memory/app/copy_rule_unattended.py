"""A copy rule's run with nobody signed in.

A rule's owner consents to a schedule for one revision. `run_unattended` makes one run
of such a rule on that consent: it reads the source as a member with the owner's grants
reads it and writes each new match as a proposal under the owner's name, for another
administrator of the destination to decide. What asked for the run, a service account
or the schedule, is named on the audit rows and is no authority for it: the run copies
what the rule selects at the consented revision and nothing a caller names.

The function reads no token and no request state. What is left of the owner's
authority is checked at every run (`copy_rule_standing.standing`), and a run that is
not allowed is recorded and proposes nothing. Each run that was made leaves one row in
`loom.memory_copy_rule_runs`, written under the rule's run claim when the run ends.

The transport writes a requested run's `memory.copy_rule.run` audit row when the
request ends. No request ends a scheduled run, so `run_unattended` writes that row.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime
from typing import Any, Literal, NamedTuple

from server.core import leases
from server.core.ch import get_client
from server.core.datetimes import naive_utc_now
from server.core.errors import ValidationError
from server.identity.domain.read_scope import WHOLE_NAMESPACE
from server.memory.api.models_copy_rules import MemoryCopyRuleRunOutput
from server.memory.app import copy_rules
from server.memory.app.copy_rule_standing import standing
from server.memory.domain import trust
from server.memory.domain.copy_rules import (
    RUN_EVENT,
    CopyRuleConditions,
    counted_run,
    next_due,
    schedule_live,
    stored_conditions,
)
from server.memory.store import copy_rule_runs as run_repo
from server.memory.store import copy_rules as repo

log = logging.getLogger(__name__)

# The wait before an attempt that failed is made again inside one call.
# not a setting: it only spaces two attempts made under one claim
RETRY_WAIT_S = 1.0


class UnattendedRun(NamedTuple):
    """What `run_unattended` did. `recorded`: a run was made and its row stored, with
    the whole answer, the outcome and reason stored, and `rule`, the rule row that ran.
    The other three made no run and stored nothing: `not_scheduled` (the rule is gone
    or its schedule is not live), `not_due` (with `next_due`, when it is) and `busy`
    (another run holds the rule's claim)."""

    state: Literal["recorded", "not_scheduled", "not_due", "busy"]
    output: MemoryCopyRuleRunOutput | None = None
    outcome: str = ""
    reason: str = ""
    next_due: datetime | None = None
    rule: dict[str, Any] | None = None


async def run_unattended(
    rule: dict[str, Any], *, trigger: str, requester: str, now: datetime, retries: int = 0
) -> UnattendedRun:
    """Run the rule `rule` names once, on its owner's consent, if it is due at `now`.
    `trigger` is what started the run (`RUN_TRIGGERS`) and `requester` the subject its
    audit rows are written under. An attempt that ends `failed` is made again after
    `RETRY_WAIT_S`, up to `retries` times, before anything is recorded: a run leaves one
    row however many attempts it took. Another attempt is made only while the claim's
    work time leaves room for it and the row.

    Everything is decided under the claim a manual run takes, from the rule and the run
    row read there: `rule` only names the rule, and the copy of it the caller holds is
    never run. A run that was made stores its row before the claim is released, so the
    next caller finds the rule not due. A row that cannot be stored raises: the earlier
    row stays, the rule is due again, and the next run finds this run's proposals in
    the destination and writes none of them twice. A scheduled run then writes its
    `RUN_EVENT` audit row under `requester`, with the subject a requested run stores."""
    from server.observability import audit

    org, namespace, rule_id = str(rule["org"]), str(rule["namespace"]), str(rule["rule_id"])
    claim = copy_rules._run_claim(org, namespace, rule_id)
    async with leases.holding(claim, ttl_s=copy_rules.RUN_CLAIM_TTL_S) as held:
        if not held:
            return UnattendedRun("busy")
        held_at = time.monotonic()
        stored = await repo.find(org, namespace, rule_id)
        if stored is None or not schedule_live(stored):
            return UnattendedRun("not_scheduled")
        last = counted_run(await run_repo.find(org, namespace, rule_id), stored["created_at"])
        due = next_due(
            live=True,
            every_hours=int(stored["schedule_hours"]),
            consented_at=stored["schedule_consented_at"],
            last_started_at=last["started_at"] if last is not None else None,
            last_outcome=str(last["outcome"]) if last is not None else "",
        )
        if due is not None and now < due:
            return UnattendedRun("not_due", next_due=due)
        output, outcome, reason = await _made(stored, trigger=trigger, requester=requester, now=now)
        # The row below is stored under this claim, whose work time is bounded. Another
        # attempt starts only in the first statement's bound of it and gets one more,
        # which leaves the row its room; cut there, the failure already made is recorded.
        bound = leases.statement_bound(copy_rules.RUN_CLAIM_TTL_S)
        for _ in range(retries):
            if outcome != "failed" or time.monotonic() - held_at > bound:
                break
            await asyncio.sleep(RETRY_WAIT_S)
            try:
                async with asyncio.timeout(bound):
                    output, outcome, reason = await _made(
                        stored, trigger=trigger, requester=requester, now=now
                    )
            except TimeoutError:
                break
        await run_repo.insert(
            run_repo.run_row(
                org=org,
                namespace=namespace,
                rule_id=rule_id,
                from_namespace=str(stored["from_namespace"]),
                revision=int(stored["revision"]),
                trigger=trigger,
                started_at=now,
                finished_at=naive_utc_now(),
                outcome=outcome,
                reason=reason,
                applied=output.applied,
                failed=output.failed,
                # After the run: the proposals it found undecided and the ones it wrote.
                pending=output.pending + output.applied,
                version=await run_repo.next_run_version(org, namespace, rule_id),
            )
        )
    answer = output.model_copy(update={"outcome": outcome, "reason": reason})
    if trigger == "schedule":
        await audit.emit(
            RUN_EVENT,
            org=org,
            namespace=namespace,
            actor=requester,
            subject=copy_rules._whole_subject(answer, stored, trigger),
        )
    return UnattendedRun("recorded", answer, outcome, reason, rule=stored)


async def _made(
    stored: dict[str, Any], *, trigger: str, requester: str, now: datetime
) -> tuple[MemoryCopyRuleRunOutput, str, str]:
    """One run of `stored`, a rule whose schedule is live: its whole answer and the
    outcome and reason to record (`RUN_REASONS`). Conditions this build cannot evaluate
    and an owner whose standing is not `ok` end the run before a memory is read. A rule
    that selects more than one evaluation judges is refused, and so is one that holds
    `served_to` while read receipts are off. Any other failure of the evaluation is the
    run's, recorded `failed` for the next run to try again: `usage_unavailable` for a
    rule that holds `served_to`, whose candidates are read through the receipts, so the
    run never falls back to the conditions that remain."""
    body, readable = stored_conditions(str(stored["conditions"]))
    if not readable:
        # Never the conditions this build does know: they would select more.
        return _nothing(stored), "refused", "conditions_unreadable"
    owner = str(stored["owner"])
    verdict = await standing(
        str(stored["org"]),
        owner,
        str(stored["from_namespace"]),
        str(stored["namespace"]),
        stored["schedule_consented_at"],
    )
    if verdict == "unverified":
        return _nothing(stored), "failed", "standing_unverified"
    if verdict != "ok":
        return _nothing(stored), "refused", verdict
    conditions = CopyRuleConditions.model_validate(body)
    try:
        output = await copy_rules.evaluated(
            stored,
            conditions,
            dry_run=False,
            scope=WHOLE_NAMESPACE,
            # The proposal names who authorized the copy, so the review that decides it
            # is never the owner's own.
            actor=trust.actor_for(owner, is_service_account=False),
            audit_actor=requester,
            trigger=trigger,
            now=now,
            ch=get_client(),
        )
    except Exception as e:  # a run that fails is recorded, so the rule is due again in an hour
        refusal = e.extra.get("reason") if isinstance(e, ValidationError) else None
        if refusal == "rule_too_wide":
            return _nothing(stored, truncated=True), "refused", "rule_too_wide"
        if refusal == "usage_unavailable":
            return _nothing(stored), "refused", "usage_unavailable"
        log.exception("copy rule %s: the unattended run failed", stored["rule_id"])
        code = "usage_unavailable" if conditions.served_to is not None else "error"
        return _nothing(stored), "failed", code
    if not output.applied and (output.reasons or {}).get("deferred"):
        return output, "waiting", "deferred"
    return output, "ran", ""


def _nothing(stored: dict[str, Any], *, truncated: bool = False) -> MemoryCopyRuleRunOutput:
    """The answer of a run that read no memory, or whose evaluation did not end: zeros
    and no rows."""
    return MemoryCopyRuleRunOutput(
        rule_id=str(stored["rule_id"]),
        revision=int(stored["revision"]),
        from_namespace=str(stored["from_namespace"]),
        conditions_sha256=copy_rules.conditions_sha256(stored),
        matched=0,
        would_apply=0,
        noop=0,
        refused=0,
        already_copied=0,
        truncated=truncated,
        dry_run=False,
    )
