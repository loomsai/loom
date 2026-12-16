"""`namespace.findings_history`: a namespace's stored finding counts by day, read-only.

The curator's scheduled pass stores the counts once a day (`loom.namespace_finding_counts`).
The table is not live memory and lives in ClickHouse under both storage authorities, so
the read needs no published-reads barrier. The op is in neither read-scope list, so a
token narrowed below the namespace is refused before the handler runs: a stored count
has no user or session to narrow by. The op takes the viewer role and withholds by kind:
below admin, the count of a worklist kind whose listing role is above the caller's role
on the namespace, or that counts such a caller only its own, is named in `not_shown` and
answered nowhere else.
"""

from __future__ import annotations

from datetime import timedelta

from server.core.datetimes import naive_utc_now as _now
from server.identity.api.models_findings_history import (
    NamespaceFindingsHistoryInput,
    NamespaceFindingsHistoryOutput,
    StoredFindingCode,
    StoredFindingDay,
)
from server.identity.app import namespace_audit, namespace_validate
from server.identity.app.namespace_worklist import caller_on
from server.knowledge.app import document_checks
from server.memory.app import finding_counts
from server.memory.domain import worklist
from server.memory.domain.finding_counts import SOURCES
from server.settings import settings

_AUDIT, _VALIDATE, _WORKLIST, _KNOWLEDGE = SOURCES


def meaning(source: str, code: str) -> str:
    """This build's sentence for a stored code, looked up at read time: the audit
    finding's, the validation check's or the document check's detail, or the worklist
    kind's reason; '' for a code or a source this build does not know."""
    if source == _AUDIT:
        return namespace_audit.meaning(code)
    if source == _VALIDATE:
        return namespace_validate.meaning(code)
    if source == _WORKLIST:
        return next((k.reason for k in worklist.KINDS if k.kind == code), "")
    if source == _KNOWLEDGE:
        return document_checks.meaning(code)
    return ""


async def handle_namespace_findings_history(
    input: NamespaceFindingsHistoryInput,
) -> NamespaceFindingsHistoryOutput:
    """Read the finding counts the curator's scheduled pass stored for a namespace."""
    caller = await caller_on(input.org, input.namespace)
    # The `days` UTC days that end today.
    since = _now().date() - timedelta(days=input.days - 1)
    found = await finding_counts.history(
        input.org, input.namespace, since=since, days=input.days, caller=caller
    )
    return NamespaceFindingsHistoryOutput(
        org=input.org,
        namespace=input.namespace,
        window_days=input.days,
        scheduled=await finding_counts.scheduled(input.org, input.namespace),
        cadence_seconds=settings.curator_cadence_seconds,
        codes=[
            StoredFindingCode(**vars(code), meaning=meaning(code.source, code.code))
            for code in found.codes
        ],
        days=[StoredFindingDay.model_validate(day) for day in found.days],
        not_shown=found.not_shown,
    )
