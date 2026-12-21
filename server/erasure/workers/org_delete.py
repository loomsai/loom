"""org_delete: each pass of the job that erases the orgs org.delete moved to `deleting`
(`server/erasure/app/org_delete.py`; docs/architecture/cells.md, "Deleting an org")."""

from __future__ import annotations

from typing import Any

from server.core import governance_journal
from server.erasure.app import org_delete
from server.workers.status import record_pass

# The share of the pass deadline a pass plans its work in; the rest is the margin for the
# statement under way when it ends.
# not a setting: the pass deadline is the knob; this only splits it from the margin
_BUDGET_SHARE = 0.8


async def run_pass() -> dict[str, Any]:
    from server.workers.registry import pass_deadline_seconds

    budget_s = pass_deadline_seconds(org_delete.WORKER) * _BUDGET_SHARE
    # Its erasures are covered by the record each org's deletion wrote first (`_wait`).
    with record_pass(org_delete.WORKER) as rec, governance_journal.journalled_by("org.delete"):
        counts = await org_delete.run(budget_s)
        rec.outcome = dict(counts)
    return counts
