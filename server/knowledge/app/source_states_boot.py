"""The copy of the document sources' sync rows into Postgres, run before a process serves
in Postgres mode.

In Postgres mode a source's sync state is a head of `loom.cursors` with its maps' entries
in `loom.cursor_entries`, beside the `knowledge_heads` it feeds. A deployment that kept
the state in ClickHouse (an upgrade from 1.4, or a move from the ClickHouse authority)
holds it as `knowledge_source:<name>` rows of `loom.code_index_state`. The copy walks
those rows in key order, a page at a time, each page in one transaction with the record
of the last key it committed, so a run cut short goes on after it and processes booting
together wait on its lock and find it ended. It leaves the rows in ClickHouse, frozen: in
Postgres mode no build writes them and only this copy reads them, so a Postgres restore to
before the copy ended copies them again (docs/architecture/rolling-upgrades.md, "Document
source sync state in Postgres").

Three callers run it: the lifespan, `loom migrate` once its files applied, and `loom
reconcile --restored postgres --apply` before its erasures run again. Until its record
reads done, every read, write and erasure of the state refuses (`pg_cursors.NotCopied`).
"""

from __future__ import annotations

import json
import logging
import time
from datetime import timedelta
from typing import Any

from server.core import mode_steps, pg, pg_cursors
from server.core.ch import query_tag
from server.core.datetimes import as_aware_utc
from server.knowledge.app.sources import SOURCES_LEASE_TTL_S
from server.knowledge.domain.sources import (
    STATE_KEY_PREFIX,
    SYNC_STATE_CONSUMER,
    SYNC_STATE_COPY,
    json_object,
)
from server.knowledge.store import source_state_copies as copies
from server.knowledge.store.sources import state_row

log = logging.getLogger("loom.knowledge.source_states_boot")

# An add resets the state, then inserts the registry row, under the namespace's sources
# lease: a registry row created later than a row's last write by more than the lease's TTL
# belongs to a source added after that write.
_ADD_BOUND = timedelta(seconds=SOURCES_LEASE_TTL_S)


async def copy_at_boot(ch: Any) -> int:
    """In Postgres mode, copy the ClickHouse sync rows into Postgres unless a run ended
    the copy; the heads copied."""
    if not pg.enabled():
        return 0
    with query_tag("boot.source_states_copy"):
        # The boot's own session: no statement timeout, and the lock is a session's.
        async with pg.migration_session() as conn:
            await conn.execute(
                "SELECT pg_advisory_lock(hashtextextended($1, 0))",
                f"loom.cursors/{SYNC_STATE_COPY}",
            )
            position = await pg_cursors.copy_position(conn, SYNC_STATE_COPY)
            if position == pg_cursors.DONE:
                return 0
            after = ("", "", "")
            if position:
                org, namespace, key = json.loads(position)
                after = (org, namespace, key)
            return await _walk(conn, after, ch)


async def _walk(conn: Any, after: tuple[str, str, str], ch: Any) -> int:
    """The walk from after `after`, to its end, then the record set done."""
    started = time.monotonic()
    copied_heads = copied_members = detail_bytes = 0
    while keys := await copies.page_keys(after, ch=ch):
        page = mode_steps.page_of((k, k.size) for k in keys)
        rows = await copies.page_rows(page[0], page[-1], ch=ch)
        registered = await copies.registered(page[0], page[-1], ch=ch)
        last = page[-1]
        page_heads, page_members = await pg_cursors.copy_page(
            conn,
            SYNC_STATE_CONSUMER,
            [_head(row, registered) for row in rows if _storable(row)],
            record=SYNC_STATE_COPY,
            position=json.dumps([last.org, last.namespace, last.state_key]),
        )
        copied_heads += page_heads
        copied_members += page_members
        detail_bytes += sum(k.size for k in page)
        after = (last.org, last.namespace, last.state_key)
    await pg_cursors.copy_page(
        conn, SYNC_STATE_CONSUMER, [], record=SYNC_STATE_COPY, position=pg_cursors.DONE
    )
    seconds = time.monotonic() - started
    log.info(
        "copied %d document source sync states with %d map entries (%d bytes of detail read) "
        "into Postgres in %.1f s, %.0f entries a second",
        copied_heads,
        copied_members,
        detail_bytes,
        seconds,
        copied_members / seconds if seconds else 0.0,
    )
    return copied_heads


def _storable(row: dict[str, Any]) -> bool:
    # Postgres stores no row of a name it cannot store, so no read asks for one.
    return not pg.unstorable((row["org"], row["namespace"], row["state_key"]))


def _head(
    row: dict[str, Any], registered: dict[tuple[str, str, str], copies.Registered]
) -> tuple[tuple[str, str, str], pg_cursors.Row]:
    """A ClickHouse sync row as a head of the source it was last written for: its name's
    registry row, unless that row was created after this row's last write (a source added
    again under the name since, its reset lost with the Postgres it went to). A row with
    no such registry row takes its own name as its id, which no registry row holds: a
    mirror's row, named by its source's id, or one an earlier source of the name left."""
    org, namespace = str(row["org"]), str(row["namespace"])
    name = str(row["state_key"]).removeprefix(STATE_KEY_PREFIX)
    held = registered.get((org, namespace, name))
    written = as_aware_utc(row["updated_at"])
    source_id = name
    if held is not None and as_aware_utc(held.created_at) <= written + _ADD_BOUND:
        source_id = held.source_id
    detail = json_object(str(row["detail"] or ""))
    return (org, namespace, name), state_row(source_id, str(row["state_value"] or ""), detail)


__all__ = ["copy_at_boot"]
