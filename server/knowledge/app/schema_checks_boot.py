"""The one-time step `heads_copied:knowledge_schema_checks` of the first boot under the
Postgres authority (`boot.MODE_STEPS`, `server/core/mode_steps.py`).

Under the Postgres authority an attached target's schema-check definition is a Postgres
row (`server/knowledge/store/pg_schema_checks.py`), and each run's result stays a row of
the ClickHouse table. The step walks the ClickHouse `define` and `remove` rows in the
table's key order, `event_id` breaking a tie, and writes each target whose newest row is a
`define` to Postgres. A target whose newest definition holds text Postgres cannot store
gets no Postgres row: it is left in ClickHouse, logged by its key, and counted when the
walk ends.

The step clears nothing. Under the Postgres authority no build writes a definition to
ClickHouse, the table's erasure steps still delete or scrub the rows there, and a Postgres
restore to before the step passed copies them again at the next boot.
"""

from __future__ import annotations

import logging
from typing import Any

from server.core import mode_steps, pg
from server.erasure.domain.scopes import Unfinished
from server.knowledge.store import pg_schema_checks
from server.knowledge.store import schema_checks as store

log = logging.getLogger("loom.knowledge.schema_checks_boot")

# Definition rows per page: a page is one ClickHouse read and one Postgres transaction.
_PAGE = 1000  # not a setting: a one-time copy's page


def mode_step(ch: Any, unfinished: Unfinished) -> mode_steps.Step:
    """The step's pages. It copies the rows of an unfinished erasure's scope too, an
    abandoned one's included, so `unfinished` is unused: a resumed saga runs
    `pg_schema_checks.erase`, which deletes or scrubs them in Postgres, and a user's
    checks are scrubbed and kept, so a copy that left them out would lose them."""
    del unfinished
    skipped = 0

    async def page(after: Any) -> mode_steps.Page:
        nonlocal skipped
        rows = await store.definition_events(after, _PAGE + 1, ch=ch)
        # The row past the page tells whether the page's last target goes on in the next.
        ahead = _target(rows[_PAGE]) if len(rows) > _PAGE else None
        rows = rows[:_PAGE]
        # The rows come in walk order, so a target's last row in the page is its newest
        # so far, and a later page's row of it is newer still.
        newest = {_target(row): row for row in rows}
        kept, dropped = [], []
        for key, row in newest.items():
            if row["event"] == "define" and pg_schema_checks.storable(row):
                kept.append(row)
                continue
            if not pg.unstorable(key):
                dropped.append(key)  # its earlier row, if a page copied one, goes
            if row["event"] == "define" and key != ahead:
                skipped += 1
                log.warning(
                    "schema checks copy: the definition of %r holds text Postgres cannot "
                    "store; left in ClickHouse",
                    key,
                )
        last = store.walk_key(rows[-1]) if ahead is not None else None
        # A boot that resumed the walk counts the pages it read; an earlier boot logged
        # the keys of its own.
        if last is None and skipped:
            log.warning(
                "schema checks copy: %d definition(s) Postgres cannot store left in ClickHouse",
                skipped,
            )

        async def insert(conn: Any) -> int:
            return await pg_schema_checks.copy(conn, kept, dropped)

        return mode_steps.Page(insert, last)

    return mode_steps.Step(page)


def _target(row: dict[str, Any]) -> tuple[str, ...]:
    return tuple(str(row[c]) for c in pg_schema_checks.KEY)
