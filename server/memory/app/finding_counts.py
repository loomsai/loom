"""The finding counts of a curator pass: a namespace's usage report, its integrity
report, its worklist and its document check, each run as its op runs it at the op's
default inputs, and folded to how many each rule counted.

The reports run in process, side by side, each under its own bound and its own read
barrier. Nothing of the transport runs, so a report writes no usage row, no audit row
and no read receipt, and with no principal its read scope is the whole namespace. A
report that raises or runs out of time is skipped by its name and the others are kept
(docs/architecture/curator.md).

The readers of the stored counts start here: `scheduled` says whether a namespace's
counts are stored from now on, `history` reads the stored days as one caller may see
them, and `alert` reads the newest stored row for the weekly reminder.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Mapping
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

from server.core.datetimes import to_naive_utc
from server.identity.api.models_namespace_catalog import (
    NamespaceAuditInput,
    NamespaceAuditOutput,
    NamespaceValidateInput,
    NamespaceValidateOutput,
)
from server.identity.api.models_worklist import NamespaceWorklistInput
from server.identity.app.namespace_audit import handle_namespace_audit
from server.identity.app.namespace_validate import handle_namespace_validate
from server.identity.app.request_scope import request_scope
from server.knowledge.app import copy_freshness, document_checks, marks_read
from server.knowledge.app.document_checks import DocumentChecks
from server.knowledge.domain import check_rules
from server.memory.app import curator_gates, worklist
from server.memory.app.search import pg_validation
from server.memory.domain import curator as codes
from server.memory.domain import finding_history
from server.memory.domain.finding_counts import SOURCES, Counts
from server.memory.domain.worklist import Caller, Waiting
from server.memory.store import finding_counts as store
from server.settings import settings
from server.workers import pass_context

log = logging.getLogger(__name__)

_AUDIT, _VALIDATE, _WORKLIST, _KNOWLEDGE = SOURCES


def fold(
    audit: NamespaceAuditOutput | None,
    validate: NamespaceValidateOutput | None,
    waiting: Waiting | None,
    knowledge: DocumentChecks | None,
) -> Counts:
    """The counts of four reports, each its answer or None for one that did not
    answer. A finding of a rule its report skipped is left out, so no skipped rule has a
    count."""
    found = Counts({}, {}, {}, [], [])
    # Each finding under the name its report gives it: a code, or a check.
    named = (
        (_AUDIT, audit, [(f.code, f) for f in audit.findings] if audit else []),
        (_VALIDATE, validate, [(f.check, f) for f in validate.findings] if validate else []),
    )
    for source, report, findings in named:
        if report is None:
            found.rules_skipped.append(source)
            continue
        skipped = set(report.coverage.rules_skipped)
        for code, finding in findings:
            if code in skipped:
                continue
            key = f"{source}.{code}"
            found.counts[key] = finding.count
            found.severity[key] = finding.severity
            found.rule_versions[key] = finding.rule_version
        found.rules_run.extend(f"{source}.{name}" for name in report.coverage.rules_run)
        found.rules_skipped.extend(f"{source}.{name}" for name in report.coverage.rules_skipped)
    _fold_worklist(found, waiting)
    _fold_knowledge(found, knowledge)
    return found


def _fold_worklist(found: Counts, waiting: Waiting | None) -> None:
    if waiting is None:
        found.rules_skipped.append(_WORKLIST)
        return
    for counted in waiting.kinds:
        key = f"{_WORKLIST}.{counted.kind.kind}"
        # A capped kind stores its total, which is a floor.
        found.counts[key] = counted.total
        found.rule_versions[key] = counted.kind.rule_version
        found.rules_run.append(key)
    found.rules_skipped.extend(
        f"{_WORKLIST}.{kind.kind}" for kind in waiting.not_listed if kind.cause == "unavailable"
    )


def _fold_knowledge(found: Counts, checks: DocumentChecks | None) -> None:
    if checks is None:
        found.rules_skipped.append(_KNOWLEDGE)
        return
    ran = set(checks.rules_run)
    for finding in checks.findings:
        if finding.code in ran:
            key = f"{_KNOWLEDGE}.{finding.code}"
            found.counts[key] = finding.count
            found.severity[key] = finding.severity
            found.rule_versions[key] = finding.rule_version
    found.rules_run.extend(f"{_KNOWLEDGE}.{code}" for code in checks.rules_run)
    found.rules_skipped.extend(f"{_KNOWLEDGE}.{code}" for code in checks.rules_skipped)


async def _waiting(org: str, namespace: str) -> Waiting:
    """The namespace's worklist as an admin reads it, with every kind counted and none
    listed. The op's handler would read as the caller of a request, and a pass has
    none. Its proposals are those `memory.proposals` shows a caller with no token
    (`capture_review.visible_to`): where the deployment requires a token, no session
    memory a writer captured, which waits for its own writer, since the stored count is
    shown to readers who are not shown another writer's capture; where it requires none,
    every proposal, all of them the single user's to see."""
    defaults = NamespaceWorklistInput.model_fields
    async with pg_validation.published_reads(org, [namespace]):
        return await worklist.waiting(
            org,
            namespace,
            defaults["window_days"].default,
            defaults["limit"].default,
            request_scope(),
            caller=Caller("admin", ""),
            kinds=[],
        )


async def _bounded[T](source: str, org: str, namespace: str, report: Awaitable[T]) -> T | None:
    """The report's answer, or None for one that raised or ran past `REPORT_SECONDS`."""
    try:
        return await asyncio.wait_for(report, codes.REPORT_SECONDS)
    except Exception as e:  # noqa: BLE001 — one report's failure must not lose the others
        log.warning(
            "curator: the %s report failed in %s/%s: %s", source, org, namespace, type(e).__name__
        )
        pass_context.note_failure(e, "findings")
        return None


async def _document_check(org: str, namespace: str) -> DocumentChecks:
    """The namespace's document check over every code, as knowledge.inspect runs it with
    no principal: a source copy past the withhold bound is left out, and each
    repository's mark namespaces are read once."""
    withheld: copy_freshness.Withheld | None = None

    async def hides(source_uri: str) -> bool:
        nonlocal withheld
        if withheld is None:  # read once, at the first address the check asks about
            withheld = await copy_freshness.withheld(org, [namespace])
        return withheld.hides(namespace, source_uri)

    return await document_checks.run_checks(
        org,
        namespace,
        codes=check_rules.CODES,
        sample_limit=0,
        hides=hides,
        mark_namespaces=marks_read.MarkNamespaces(org, op="knowledge.inspect"),
        full=True,
    )


async def reports(org: str, namespace: str) -> Counts:
    """Run the four reports of the namespace side by side and fold what answered."""
    audit, validate, waiting, knowledge = await asyncio.gather(
        _bounded(
            _AUDIT,
            org,
            namespace,
            handle_namespace_audit(NamespaceAuditInput(org=org, namespace=namespace)),
        ),
        _bounded(
            _VALIDATE,
            org,
            namespace,
            handle_namespace_validate(NamespaceValidateInput(org=org, namespace=namespace)),
        ),
        _bounded(_WORKLIST, org, namespace, _waiting(org, namespace)),
        _bounded(
            _KNOWLEDGE,
            org,
            namespace,
            _document_check(org, namespace),
        ),
    )
    return fold(audit, validate, waiting, knowledge)


async def scheduled(org: str, namespace: str) -> bool:
    """Whether the namespace's counts are stored from now on: the curator worker is
    among the enabled workers and the namespace's curator mode is not `off`. It says
    nothing about the days already stored."""
    return await curator_gates.deployment_on() and await curator_gates.mode_on(org, namespace)


@dataclass(frozen=True)
class History:
    """A namespace's stored days as one caller reads them."""

    # Every code an answered day counted, once, by source and code.
    codes: list[finding_history.Code]
    # The stored days, newest first, as `store.stored_days` answers them.
    days: list[dict[str, Any]]
    # The keys of the worklist kinds the caller is not shown
    # (`finding_history.shown_worklist`), which the days read held: they are in no day
    # and no code.
    not_shown: list[str]


async def history(org: str, namespace: str, *, since: date, days: int, caller: Caller) -> History:
    """The namespace's stored days from `since` on, `days` at most, as `caller` may
    read them: the key of a worklist kind the caller is not shown is withheld from every
    day before it is compared with the day before it."""
    rows = await store.stored_days(
        org,
        namespace,
        since=since,
        limit=days,
        shown_worklist=finding_history.shown_worklist(caller),
    )
    # The same list on every day read: the keys hidden from the whole read.
    return History(finding_history.codes(rows), rows, rows[0]["not_shown"] if rows else [])


@dataclass(frozen=True)
class Alert:
    """What the newest stored row of a namespace says to the weekly reminder."""

    # The audit findings graded `critical`, as the report's `criticals`; None when the
    # row holds no audit key: the audit did not run in that pass.
    audit_critical: int | None
    # The rows flagged by checks of severity `error`, as the validation's `errors`; None
    # when the row holds no validation key.
    validate_errors: int | None
    # The newest row is older than two cadences: its counts are not today's.
    stale: bool


def _of(source: str, row: Mapping[str, Any], severity: str) -> list[str] | None:
    """The keys of `source` the row stored under `severity`; None when the row counted
    no key of the source."""
    ran = [key for key in row["ran"] if key.startswith(f"{source}.")]
    if not ran:
        return None
    return [key for key in ran if row["severity"].get(key) == severity]


async def alert(org: str, namespace: str, now: datetime) -> Alert | None:
    """The critical audit findings and the validation errors of the namespace's newest
    stored row, as of `now`. None when counts are not meant to be stored (the table is
    not read) or when the namespace never stored one. A row older than two cadences is
    stale and its counts are not read. A warning, an info finding and a worklist kind
    are in neither number. A mode or a row that cannot be read raises."""
    if not await scheduled(org, namespace):
        return None
    since = to_naive_utc(now).date() - timedelta(days=store.RETENTION_DAYS)
    rows = await store.stored_days(org, namespace, since=since, limit=1)
    if not rows:
        return None
    (row,) = rows
    oldest = to_naive_utc(now) - timedelta(seconds=2 * settings.curator_cadence_seconds)
    if to_naive_utc(row["computed_at"]) < oldest:
        return Alert(None, None, stale=True)
    critical = _of(_AUDIT, row, "critical")
    errors = _of(_VALIDATE, row, "error")
    return Alert(
        audit_critical=None if critical is None else len(critical),
        validate_errors=(
            None if errors is None else sum(int(row["counts"].get(key, 0)) for key in errors)
        ),
        stale=False,
    )
