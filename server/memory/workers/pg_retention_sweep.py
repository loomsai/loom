"""Postgres retention worker for the memory plane: deletes idempotency keys past their
retention, erased memories' ids past LOOM_PG_ERASURE_EVIDENCE_HOURS, settled deliveries
past the insert bound (`pg_memory.complete`), staged vectors no delivery owes any more
(`pg_memory.sweep_staged`), content delivery rows past their lease and the insert bound
(`content_deliveries.sweep_expired`), the memory.delete_version check jobs (`loom.jobs`,
kind `delete_version_check`) once finished, or 30 days after their enqueue whatever their
state, as loom.delete_version_checks' TTL drops its rows, whether or not the
delete_version_check worker runs, context offload heads past their expiry with their
bucket objects (`pg_context_offloads.sweep_expired`), and each publish kind's jobs once they
delivered or were cancelled and no run of them may send (`pg_publish_jobs.sweep`). Each
sweep deletes in keyset batches from the cursor its last pass left, until each is caught up
or half the pass deadline has gone (`server.workers.pg_sweep`). Each pass first reads the
swept tables' vacuum statistics and sizes and the database's transaction id ages and xmin
horizon for the gauges. Runs only under the Postgres authority, whatever
LOOM_PG_DELIVERY_ENABLED says.
"""

from __future__ import annotations

from server.core import governance_journal
from server.workers import pg_publish_jobs, pg_sweep

WORKER = "pg_retention_sweep"
TABLES = (
    "idempotency",
    "erased_memories",
    "memory_deliveries",
    "memory_vector_stage",
    "content_deliveries",
    "context_offloads",
    "jobs",
)


def sweeps() -> list[pg_sweep.Sweep]:
    from server.core import content_deliveries, idempotency
    from server.memory.store import pg_context_offloads, pg_delete_checks, pg_memory
    from server.memory.workers import pg_delivery

    return [
        pg_sweep.Sweep(
            "expired_keys", "idempotency", idempotency.sweep_expired, idempotency.expired_age
        ),
        pg_sweep.Sweep(
            "expired_evidence",
            "erased_memories",
            pg_memory.sweep_erasure_evidence,
            pg_memory.erasure_evidence_age,
        ),
        pg_sweep.Sweep(
            "swept_settled", "memory_deliveries", pg_memory.sweep_settled, pg_memory.settled_age
        ),
        pg_sweep.Sweep(
            "swept_staged", "memory_vector_stage", pg_memory.sweep_staged, pg_memory.staged_age
        ),
        pg_sweep.Sweep(
            "swept_content",
            "content_deliveries",
            content_deliveries.sweep_expired,
            content_deliveries.expired_age,
        ),
        pg_sweep.Sweep(
            "swept_delete_checks",
            "jobs",
            pg_delete_checks.sweep_finished,
            pg_delete_checks.finished_age,
        ),
        pg_sweep.Sweep(
            "expired_delete_checks",
            "jobs",
            pg_delete_checks.sweep_expired,
            pg_delete_checks.expired_age,
        ),
        pg_sweep.Sweep(
            "expired_offloads",
            "context_offloads",
            pg_context_offloads.sweep_expired,
            pg_context_offloads.expired_age,
        ),
        *(pg_publish_jobs.sweep(publisher) for publisher in pg_delivery.PUBLISHERS),
    ]


async def run_pass() -> pg_sweep.SweepRun:
    with governance_journal.not_journalled("pg.retention_sweep"):
        return await pg_sweep.run_worker(WORKER, TABLES, sweeps(), database=True)
