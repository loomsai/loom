"""The one-time steps of the first boot under the Postgres authority that copy the
document-source registry (`STEPS`; `boot.MODE_STEPS`, `server/core/mode_steps.py`).

Under the Postgres authority the document-source registry, its push setup, its mirrors, its
retirement queue and its exclusion lists are Postgres rows
(`server/knowledge/store/pg_sources.py`, `pg_source_push.py`, `pg_knowledge_mirrors.py`,
`pg_source_retirements.py`, `pg_source_exclusions.py`). The registry's, push setups' and
mirrors' steps walk their ClickHouse tables, none of them partitioned, in key order
(`boot_copies.walk`). The queue's and the lists' steps walk their key prefixes of
`loom.code_index_state` as the sync rows' copy reads that table (`source_state_copies`), a
page holding up to 16 MiB of details, since a list holds up to 256 KiB. Each step writes
each key's newest row to Postgres, retired sources and forgotten mirrors included: a
retired name still holds its source id, and a forgotten mirror its name, until the
namespace's erasure. The queue's step copies only the pending entries. A row holding text
Postgres cannot store is left in ClickHouse, and the page's log line names its key and
counts it. A copied mirror keeps its ClickHouse version's time as its `written_at`, so a
restore's replay does not count it as written after an erasure.

Each step copies the rows of an unfinished erasure's scope too, an abandoned one's included:
a resumed saga's `pg_knowledge_sources.retire` (which also deletes the queue's entries and
the lists), `pg_source_push.delete` and `pg_knowledge_mirrors.forget` reach them in
Postgres, so a copy that left them out would free a name that saga has not retired yet. A
step leaves out the rows of an org whose deletion has passed its Postgres batches
(`past_batches`, read once): the deletion would delete no row copied now, and its count
would find it.

None clears anything. Under the Postgres authority no request reads the copied rows
again; the erasure steps still retire, delete or forget them there, and a Postgres restore
to before a step passed copies them again, in `loom reconcile` (`copy_after_restore`) or at
the next boot.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, NamedTuple

from server.core import boot_copies, mode_steps, pg
from server.core.errors import ValidationError
from server.knowledge.domain.source_exclusions import STATE_KEY_PREFIX as EXCLUSIONS_PREFIX
from server.knowledge.store import (
    pg_knowledge_mirrors,
    pg_source_exclusions,
    pg_source_push,
    pg_source_retirements,
    pg_sources,
    source_retirements,
)
from server.knowledge.store import source_state_copies as state_copies

log = logging.getLogger("loom.knowledge.sources_boot")

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)

# Reads the orgs whose open deletion has passed its Postgres batches
# (`server.erasure.store.org_deletions.past_batches`).
PastBatches = Callable[[], Awaitable[frozenset[str]]]
# Reads the page past a cursor (None at the start): its rows, and the next page's cursor or
# None once the page was the tail.
Read = Callable[[str | None], Awaitable[tuple[list[dict[str, Any]], str | None]]]


class Table(NamedTuple):
    name: str
    key: tuple[str, str, str]  # its sort key, all Strings
    columns: tuple[str, ...]  # what a step reads of each row


SOURCES = Table(
    "loom.knowledge_sources",
    ("org", "namespace", "name"),
    tuple(
        "toString(source_id) AS source_id" if c == "source_id" else c for c in pg_sources.COLUMNS
    ),
)
PUSH = Table(
    "loom.knowledge_source_push",
    ("org", "namespace", "source_id"),
    (*pg_source_push.COLUMNS, "source_class", "updated_at"),
)
MIRRORS = Table(
    "loom.knowledge_mirrors",
    ("org", "namespace", "mirror"),
    ("org", "namespace", "mirror", "deleted", "version"),
)


def _state_rows(ch: Any, prefix: str) -> Read:
    """Reads the `prefix` rows of `loom.code_index_state`, a page bounded by their details'
    bytes (`source_state_copies`)."""

    async def read(after: str | None) -> tuple[list[dict[str, Any]], str | None]:
        org, namespace, key = json.loads(after) if after else ("", "", "")
        keys = await state_copies.page_keys((org, namespace, key), prefix=prefix, ch=ch)
        if not keys:
            return [], None
        taken = mode_steps.page_of((k, k.size) for k in keys)
        rows = await state_copies.page_rows(taken[0], taken[-1], prefix=prefix, ch=ch)
        last = taken[-1]
        # JSON text, as `boot_copies.walk`'s cursor: jsonb refuses the escape of a NUL.
        return rows, json.dumps([last.org, last.namespace, last.state_key])

    return read


def _step[T](
    read: Read,
    prepare: Callable[[list[dict[str, Any]]], list[T]],
    copy: Callable[[Any, list[T]], Awaitable[int]],
    past_batches: PastBatches,
) -> mode_steps.Step:
    """Reads a page at a time and leaves out the orgs `past_batches` names: `prepare` turns
    a page's rows into what `copy` writes, and logs each row it leaves in ClickHouse."""
    deleting: frozenset[str] | None = None

    async def page(after: Any) -> mode_steps.Page:
        nonlocal deleting
        if deleting is None:
            deleting = await past_batches()
        rows, last = await read(after)
        found = prepare([r for r in rows if r["org"] not in deleting])

        async def insert(conn: Any) -> int:
            return await copy(conn, found)

        return mode_steps.Page(insert, last)

    return mode_steps.Step(page)


def _table_step(
    what: str,
    table: Table,
    storable: Callable[[dict[str, Any]], bool],
    copy: Callable[[Any, list[dict[str, Any]]], Awaitable[int]],
    ch: Any,
    past_batches: PastBatches,
) -> mode_steps.Step:
    async def read(after: str | None) -> tuple[list[dict[str, Any]], str | None]:
        return await boot_copies.walk(ch, table.name, table.key, table.columns, after)

    return _step(read, lambda rows: _kept(what, rows, storable, table.key[2]), copy, past_batches)


def _kept(
    what: str, rows: list[dict[str, Any]], storable: Callable[[dict[str, Any]], bool], key: str
) -> list[dict[str, Any]]:
    """The `rows` Postgres can store; each other row's key, its third column `key`, is
    logged."""
    kept, left = [], []
    for r in rows:
        if storable(r):
            kept.append(r)
        else:
            left.append((r["org"], r["namespace"], r[key]))
    _log_left(what, left)
    return kept


def _log_left(
    what: str, keys: list[tuple[str, str, str]], why: str = "Postgres cannot store"
) -> None:
    # repr, as a key may hold the NUL character that kept its row out.
    if keys:
        log.warning("%s copy: %d row(s) %s left in ClickHouse: %r", what, len(keys), why, keys)


def _texts(row: dict[str, Any], columns: Sequence[str]) -> bool:
    return not any(pg.unstorable(row[c]) for c in columns)


async def _copy_push(conn: Any, rows: list[dict[str, Any]]) -> int:
    return await pg_source_push.copy(conn, [(r, r["updated_at"]) for r in rows])


async def _copy_mirrors(conn: Any, rows: list[dict[str, Any]]) -> int:
    # A mirror's version is its write time in nanoseconds since the epoch.
    found = [
        (
            r["org"],
            r["namespace"],
            r["mirror"],
            bool(r["deleted"]),
            _EPOCH + timedelta(microseconds=int(r["version"]) // 1000),
        )
        for r in rows
    ]
    return await pg_knowledge_mirrors.copy(conn, found)


def sources_step(ch: Any, past_batches: PastBatches) -> mode_steps.Step:
    """`heads_copied:knowledge_sources`: each source name's newest registry row."""
    return _table_step(
        "document sources", SOURCES, pg_sources.storable, pg_sources.copy, ch, past_batches
    )


def push_step(ch: Any, past_batches: PastBatches) -> mode_steps.Step:
    """`heads_copied:knowledge_source_push`: each source's newest push setup."""
    columns = (*pg_source_push.COLUMNS, "source_class")
    return _table_step(
        "source push setups",
        PUSH,
        lambda r: _texts(r, columns),
        _copy_push,
        ch,
        past_batches,
    )


def mirrors_step(ch: Any, past_batches: PastBatches) -> mode_steps.Step:
    """`heads_copied:knowledge_mirrors`: each mirror's newest row, live or forgotten."""
    return _table_step(
        "mirrors",
        MIRRORS,
        lambda r: _texts(r, ("org", "namespace", "mirror")),
        _copy_mirrors,
        ch,
        past_batches,
    )


def _pending_entries(rows: list[dict[str, Any]]) -> list[list[Any]]:
    """The column values of each pending entry in `rows`; each one that does not parse or
    Postgres cannot store is logged."""
    found, left = [], []
    # A finished entry is no row of the Postgres queue, so nothing of it is left behind.
    for r in rows:
        if r["state_value"] != "pending":
            continue
        try:
            found.append(pg_source_retirements.values_of(source_retirements.from_row(r)))
        except (ValidationError, ValueError, KeyError, TypeError):
            left.append((r["org"], r["namespace"], r["state_key"]))
    _log_left("source retirement entries", left, "that do not parse or Postgres cannot store")
    return found


def retirements_step(ch: Any, past_batches: PastBatches) -> mode_steps.Step:
    """`heads_copied:knowledge_source_retirements`: each pending entry of the retirement
    queue. An entry that does not parse, which the retirement worker could never act on,
    is left in ClickHouse and logged with the rows Postgres cannot store."""
    read = _state_rows(ch, source_retirements.PREFIX)
    return _step(read, _pending_entries, pg_source_retirements.copy, past_batches)


async def _copy_exclusions(conn: Any, rows: list[dict[str, Any]]) -> int:
    found = [
        (
            r["org"],
            r["namespace"],
            str(r["state_key"]).removeprefix(EXCLUSIONS_PREFIX),
            r["state_value"],
            r["detail"],
            r["updated_at"],
        )
        for r in rows
    ]
    return await pg_source_exclusions.copy(conn, found)


def exclusions_step(ch: Any, past_batches: PastBatches) -> mode_steps.Step:
    """`heads_copied:knowledge_source_exclusions`: each source name's exclusion list."""
    columns = ("org", "namespace", "state_key", "state_value", "detail")
    return _step(
        _state_rows(ch, EXCLUSIONS_PREFIX),
        lambda rows: _kept(
            "source exclusion lists", rows, lambda r: _texts(r, columns), "state_key"
        ),
        _copy_exclusions,
        past_batches,
    )


# The steps above by their names in `boot.MODE_STEPS`, in its order.
STEPS: dict[str, Callable[[Any, PastBatches], mode_steps.Step]] = {
    "heads_copied:knowledge_sources": sources_step,
    "heads_copied:knowledge_source_push": push_step,
    "heads_copied:knowledge_mirrors": mirrors_step,
    "heads_copied:knowledge_source_retirements": retirements_step,
    "heads_copied:knowledge_source_exclusions": exclusions_step,
}


async def copy_after_restore(ch: Any, past_batches: PastBatches) -> int:
    """`loom reconcile --restored postgres --apply`, before it reads a source: each step
    whose record the restore took back runs again, as the next boot would run it, so the
    reconcile finds the sources ClickHouse kept. The rows copied."""
    copied = 0
    for name, make in STEPS.items():
        copied += await mode_steps.run_once(name, make(ch, past_batches))
    return copied
