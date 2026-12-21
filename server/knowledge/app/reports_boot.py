"""The one-time step `heads_copied:knowledge_reports` of the first boot under the Postgres
authority (`boot.MODE_STEPS`, `server/core/mode_steps.py`).

Under the Postgres authority a knowledge report is a Postgres head
(`server/knowledge/store/pg_reports.py`). The step copies each ClickHouse report's latest
version there, in the table's key order, a page per transaction (`mode_steps.heads_step`).
A report holding text Postgres cannot store outside its words, or a count past bigint,
gets no head: it is left in ClickHouse and logged by its key.

The step clears nothing. Under the Postgres authority no build writes the ClickHouse table,
the reports' ClickHouse erasure steps still reach the rows there, and a Postgres restore to
before the step passed copies them again at the next boot.
"""

from __future__ import annotations

from typing import Any

from server.core import mode_steps
from server.erasure.domain.scopes import Unfinished
from server.knowledge.store import pg_reports
from server.knowledge.store import reports as store


def mode_step(ch: Any, unfinished: Unfinished) -> mode_steps.Step:
    """The step's pages. It copies the reports of an unfinished erasure's scope too, an
    abandoned one's included, so `unfinished` is unused: a resumed saga runs
    `pg_reports.delete`, which deletes or clears them in Postgres, and a user's erasure
    keeps the reports they only maintained, so a copy that left them out would lose them."""
    del unfinished

    return mode_steps.heads_step(
        ch,
        store.FROZEN,
        copyable=pg_reports.copyable,
        encode=pg_reports.copy_columns,
        insert=pg_reports.copy,
    )
