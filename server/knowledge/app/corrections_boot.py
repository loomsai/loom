"""The one-time step `heads_copied:corrections` of the first boot under the Postgres
authority (`boot.MODE_STEPS`, `server/core/mode_steps.py`).

Under the Postgres authority a correction is a Postgres head
(`server/knowledge/store/pg_corrections.py`). The step copies each ClickHouse correction's
latest version there, in the table's key order, a page per transaction
(`mode_steps.heads_step`). A correction holding text Postgres cannot store outside its
words, or a version past bigint, gets no head: it is left in ClickHouse and logged by its
key.

The step clears nothing. Under the Postgres authority no build writes the ClickHouse table,
the corrections' ClickHouse erasure steps still reach the rows there, and a Postgres restore
to before the step passed copies them again at the next boot.
"""

from __future__ import annotations

from typing import Any

from server.core import mode_steps
from server.erasure.domain.scopes import Unfinished
from server.knowledge.store import corrections as store
from server.knowledge.store import pg_corrections


def mode_step(ch: Any, unfinished: Unfinished) -> mode_steps.Step:
    """The step's pages. It copies the corrections of an unfinished erasure's scope too, an
    abandoned one's included, so `unfinished` is unused: a resumed saga runs
    `pg_corrections.delete`, which deletes or clears them in Postgres, and a user's erasure
    keeps the corrections they only decided, so a copy that left them out would lose them."""
    del unfinished

    return mode_steps.heads_step(
        ch,
        store.FROZEN,
        copyable=pg_corrections.copyable,
        encode=pg_corrections.copy_columns,
        insert=pg_corrections.copy,
    )
