"""The send of `record.publish` jobs: what a records commit owes ClickHouse, its records,
then their field rows, then their conflicts (`pg_records` holds the payload and the
statements). The delivery worker's publish loop runs it for every job not yet sent
(`PUBLISHER`); a record writer runs it after its commit (`send_held`), as a request's
retirement of records does (`retire`).
"""

from __future__ import annotations

import contextlib
import logging
from collections.abc import Sequence
from typing import Any

from server.core import jobs, pg_lease
from server.core.error_summary import error_summary
from server.memory.domain.record_kinds import KINDS
from server.memory.store import pg_records
from server.settings import settings
from server.workers import pg_publish_jobs

log = logging.getLogger(__name__)


async def send(batch: Sequence[jobs.Job]) -> None:
    """The rows the batch's jobs carry, each page in a committed insert of its projection,
    in the order `pg_records.publish_rows` gives them."""
    async for table, rows in pg_records.publish_rows(batch, settings.pg_publish_insert_rows):
        await pg_publish_jobs.insert(table, rows)


PUBLISHER = pg_publish_jobs.Publisher(pg_records.KIND, pg_records.RECORDS, send=send)


async def send_held(job: jobs.Job, **made: Any) -> None:
    """Send the rows of the writer's held job under its lease, then delete the job
    (`jobs.finish_held`). A send that fails or outlasts the lease releases the job to the
    publish loop and raises PublicationPending with `made`."""
    try:
        with pg_lease.leased(job.deadline):
            await send([job])
    except Exception as e:  # noqa: BLE001 — the commit stands; the publish loop sends the job
        try:
            await jobs.fail(
                job, error_summary(e), retry_after_s=settings.pg_delivery_interval_seconds
            )
        except Exception as lost:  # noqa: BLE001 — a job left running is due once its lease ends
            log.warning("record job %s not released: %s", job.id, error_summary(lost))
        raise pg_lease.PublicationPending.after(e, **made) from None
    try:
        await jobs.finish_held(job)
    except jobs.JobLost:
        pass  # fenced while the send ran: the fence waited it out and cleaned after it
    except Exception as e:  # noqa: BLE001 — the rows are in; the loop resends once the lease ends
        log.warning("record job %s not completed: %s", job.id, error_summary(e))


async def retire(org: str, namespace: str, keys: Sequence[str], *, kind: str, status: str) -> None:
    """A request's retirement under Postgres of the records of rows of `kind` at `keys`
    (`pg_records.retire`), then the send of their job. A failed send is left to the
    publish loop: the retirement is committed, and the kind's reads serve the heads."""
    schema = KINDS[kind].schema
    job = await pg_records.retire(
        org, namespace, kind=kind, schema_name=schema, keys=keys, status=status
    )
    if job is not None:
        with contextlib.suppress(pg_lease.PublicationPending):
            await send_held(job)
