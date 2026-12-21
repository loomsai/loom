"""The vocabulary ref follow pass follows each repository's code refs to its indexed head
and flags an entry whose code was renamed, changed or removed
(`server.identity.app.ontology_refs_pass`).

The same module runs the second registry row, the hourly reconcile pass
(`run_reconcile_pass`): it makes the ref rows match the entries' stored refs, and deletes
those of a repository whose retirement is persisted (`server.identity.app.ontology_refs`).
"""

from __future__ import annotations

import logging
import time
from typing import Any

from server.core.ch import query_tag
from server.settings import settings
from server.workers.status import log_pass_errors, record_pass

log = logging.getLogger(__name__)

RECONCILE_PASS_S = 300.0  # not a setting: the reconcile pass's budget


async def run_pass() -> dict[str, Any]:
    """The follow pass: every repository with refs or owed entries, until 0.9 of
    ontology_code_refs_max_pass_seconds, so it ends before the supervisor's cut."""
    from server.code.app import memory_links as code
    from server.code.domain.index.repos import derived_once
    from server.identity.app import ontology_refs_pass

    until = time.monotonic() + 0.9 * float(settings.ontology_code_refs_max_pass_seconds)
    result = ontology_refs_pass.RefsResult()
    with (
        record_pass("ontology_code_refs") as rec,
        derived_once(),
        query_tag(ontology_refs_pass.TAG),
    ):
        await code.refresh_repos()
        await ontology_refs_pass.follow_all(result, until=until)
        rec.outcome = result.as_dict()
        log_pass_errors(log, "ontology_code_refs", result.errors)
    return result.as_dict()


async def run_reconcile_pass() -> dict[str, Any]:
    """The vocabulary ref reconcile pass makes the ref rows match the entries' stored refs
    and deletes those of a repository whose retirement is persisted, until 0.9 of its
    budget."""
    from server.identity.app import ontology_refs

    until = time.monotonic() + 0.9 * RECONCILE_PASS_S
    result = ontology_refs.RefsReconcileResult()
    with (
        record_pass("ontology_code_refs_reconcile") as rec,
        query_tag("identity.ontology_refs.reconcile"),
    ):
        await ontology_refs.reconcile(result, until=until)
        rec.outcome = result.as_dict()
        log_pass_errors(log, "ontology_code_refs_reconcile", result.errors)
    return result.as_dict()
