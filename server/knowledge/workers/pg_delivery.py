"""Knowledge delivery worker: publishes the knowledge documents a request committed to
the Postgres authority but did not publish to ClickHouse
(`server.knowledge.app.pg_delivery`). Expired deletion evidence, settled deliveries and
expired ingestion jobs are the retention worker's
(`server.knowledge.workers.pg_retention_sweep`). Runs only under the Postgres authority.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from server.core import governance_journal
from server.core.error_summary import error_summary
from server.settings import settings
from server.workers import pass_context
from server.workers.status import record_pass

log = logging.getLogger(__name__)


@dataclass
class KnowledgeDeliveryResult:
    claimed: int = 0
    published: int = 0
    failed: int = 0


async def run_pass() -> KnowledgeDeliveryResult:
    from server.knowledge.app.pg_delivery import publish_due

    result = KnowledgeDeliveryResult()
    with (
        record_pass("knowledge_pg_delivery") as rec,
        governance_journal.not_journalled("pg.delivery"),
    ):
        await _read_backlog()
        result.claimed, result.published, result.failed = await publish_due(
            settings.pg_delivery_batch_rows
        )
        rec.outcome = {
            "claimed": result.claimed,
            "published": result.published,
            "failed": result.failed,
        }
    if not result.claimed:
        pass_context.mark_idle()
    return result


async def _read_backlog() -> None:
    """The knowledge backlog for the pipeline gauges, first in the pass so a pass that
    fails on ClickHouse still takes it."""
    from server.knowledge.store import pg_documents
    from server.observability import pg_pipeline

    try:
        pg_pipeline.set_backlog(
            "knowledge", await pg_documents.backlog(settings.pg_backlog_count_cap)
        )
    except Exception as e:  # noqa: BLE001 — the pass's publishes must not wait on a gauge
        log.warning("knowledge_pg_delivery: backlog not read: %s", error_summary(e))
