"""The document anchor follow pass checks each trunk whose head moved or whose anchors a
write changed, and marks the sections whose code changed
(`server.knowledge.app.anchor_pass`).

The same module runs the second registry row, the reconcile pass (`run_reconcile_pass`):
it checks the pages built from other documents (`server.knowledge.app.link_pass`), then
re-parses documents whose parse record is behind them
(`server.knowledge.app.anchor_reconcile`), so a reconcile backlog never delays the
follow."""

from __future__ import annotations

import logging
import time
from typing import Any

from server.settings import settings
from server.workers.status import log_pass_errors, record_pass

log = logging.getLogger(__name__)

RECONCILE_PASS_S = 300.0  # not a setting: the reconcile pass's budget


async def run_pass() -> dict[str, Any]:
    """The follow pass: every repository with work, oldest lag first, until 0.9 of
    code_doc_anchors_max_pass_seconds, so it ends before the supervisor's cut."""
    from server.code.app import memory_links as code
    from server.code.domain.index.repos import derived_once
    from server.knowledge.app import anchor_pass

    until = time.monotonic() + 0.9 * float(settings.code_doc_anchors_max_pass_seconds)
    result = anchor_pass.AnchorPassResult()
    with record_pass("code_doc_anchors") as rec, derived_once():
        await code.refresh_repos()
        await anchor_pass.follow_all(result, until=until)
        rec.outcome = result.as_dict()
        log_pass_errors(log, "code_doc_anchors", result.errors)
    return result.as_dict()


async def run_reconcile_pass() -> dict[str, Any]:
    """The document anchor reconcile pass checks the pages built from other documents,
    then re-parses the documents whose parse record is behind them. The links leg has the
    first fifth of 0.9 of its budget; then a page of each org with documents a turn,
    until each org's cycle ends or 0.9 of the budget (what the links leg leaves of its
    share flows on)."""
    from server.knowledge.app import anchor_pass, anchor_reconcile, link_pass

    budget = 0.9 * RECONCILE_PASS_S
    start = time.monotonic()
    result = anchor_pass.AnchorPassResult()
    with record_pass("code_doc_anchors_reconcile") as rec:
        await link_pass.verify_links(result, until=start + 0.2 * budget)
        await anchor_reconcile.reconcile(result, until=start + budget)
        rec.outcome = result.as_dict()
        log_pass_errors(log, "code_doc_anchors_reconcile", result.errors)
    return result.as_dict()
