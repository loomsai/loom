"""The one-time step `heads_copied:record_schemas` of the first boot under the Postgres
authority (`boot.MODE_STEPS`, `server/core/mode_steps.py`).

Under the Postgres authority a namespace's record schemas are rows of Postgres
loom.record_schemas (`server/memory/store/pg_record_schemas.py`). The step walks
loom.memory_schemas in key order (`boot_copies.walk`) and writes each name's newest row to
Postgres with the fields of its schema id from loom.memory_schema_fields, every status
included. A name holding text Postgres cannot store gets no Postgres row: it is left in
ClickHouse, logged by its key and counted when the walk ends.

A record schema holds no memory content and no erasure step reaches it, only the org's
deletion, which deletes the Postgres rows too. So the rows of an unfinished erasure's scope
are copied with the rest, and the step leaves out the rows of an org whose deletion has
passed its Postgres batches (`past_batches`, read once): the deletion would delete no row
copied now, and its count would find it.

The step clears nothing. Under the Postgres authority no build writes either ClickHouse
table, and a Postgres restore to before the step passed copies them again at the next
boot.
"""

from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from typing import Any

from server.core import mode_steps
from server.memory.store import pg_record_schemas, record_schemas

log = logging.getLogger("loom.memory.record_schemas_boot")


def mode_step(ch: Any, past_batches: Callable[[], Awaitable[frozenset[str]]]) -> mode_steps.Step:
    """The step's pages, leaving out the orgs `past_batches` names."""
    deleting: frozenset[str] | None = None
    skipped = 0

    async def page(after: Any) -> mode_steps.Page:
        nonlocal deleting, skipped
        if deleting is None:
            deleting = await past_batches()
        rows, last = await record_schemas.copy_page(after, ch=ch)
        kept = []
        for row in rows:
            if row["org"] in deleting:
                continue
            if pg_record_schemas.storable(row):
                kept.append(row)
                continue
            skipped += 1
            key = tuple(row[c] for c in pg_record_schemas.KEY)
            log.warning(
                "record schemas copy: the key %r holds text Postgres cannot store; left in "
                "ClickHouse",
                key,
            )
        # A boot that resumed the walk counts the pages it read; an earlier boot logged
        # the keys of its own.
        if last is None and skipped:
            log.warning(
                "record schemas copy: %d schema(s) Postgres cannot store left in ClickHouse",
                skipped,
            )

        async def insert(conn: Any) -> int:
            return await pg_record_schemas.copy(conn, kept)

        return mode_steps.Page(insert, last)

    return mode_steps.Step(page)
