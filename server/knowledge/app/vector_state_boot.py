"""The one-time step `state_copied:chunk_vector_state` of the first boot under the
Postgres authority (`boot.MODE_STEPS`, `server/core/mode_steps.py`).

Under the Postgres authority the document vector index and postings state is Postgres's
alone (`pg_state`). A deployment that kept it in ClickHouse (an upgrade from 1.4, or a
move from the ClickHouse authority) holds it in `loom.chunk_vector_state` there. The step
reads that table in key order, `PAGE_ROWS` rows a page, and inserts each page's rows in
the transaction that records its cursor, so a walk cut short goes on after the last page
it committed. Each row keeps its version to the millisecond, so a copied build row still
names its reset and a terms row its terms_reset, and no build or postings sweep begins
again. A row whose names Postgres cannot store is left out. The cursor is the last key a
page read, kept through `pg.keep_text`, so a page of such rows still moves the walk on. A
page shorter than `PAGE_ROWS` ends the step. The step leaves the ClickHouse table as it
is: no process writes it under the Postgres authority, and a namespace erasure deletes
its rows in both stores.
"""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING, Any

from server.core import mode_steps, pg
from server.core.vectors.index import pg_state
from server.knowledge.store import vector_state_copy

if TYPE_CHECKING:
    from server.erasure.domain.scopes import Unfinished

log = logging.getLogger(__name__)

STEP = "state_copied:chunk_vector_state"
PAGE_ROWS = 5000  # not a setting: at most seven rows a namespace, one walk per deployment


def mode_step(ch: Any, unfinished: Unfinished) -> mode_steps.Step:
    """The step `boot.carry_moved_queues` runs. `unfinished` is not applied: the state is
    keyed by namespace, not by user, and an unfinished user erasure's pending reset is how
    its resumed drop finds the namespaces it was dropping. An unfinished namespace erasure
    deletes the copied rows itself (`pg_vector_state.delete`)."""

    async def page(after: Any) -> mode_steps.Page:
        org, namespace, slot = ("", "", "") if after is None else pg.restore_text(after)
        rows = await vector_state_copy.page((org, namespace, slot), PAGE_ROWS, ch=ch)
        copied = [r for r in map(pg_state.copied_row, rows) if r is not None]
        if len(copied) < len(rows):
            log.warning(
                "%s: %d row(s) whose names Postgres cannot store left out",
                STEP,
                len(rows) - len(copied),
            )

        async def insert(conn: Any) -> int:
            return await pg_state.copy_rows(conn, copied)

        if len(rows) < PAGE_ROWS:
            return mode_steps.Page(insert, None)
        end = rows[-1]
        return mode_steps.Page(
            insert, pg.keep_text([str(end["org"]), str(end["namespace"]), str(end["slot"])])
        )

    return mode_steps.Step(page)
