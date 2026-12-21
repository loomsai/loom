"""The first boot's steps `heads_copied:records` and `heads_copied:record_fields` under
the Postgres authority (`boot.MODE_STEPS`, `server/core/mode_steps.py`), and `loom
reconcile`'s repair of the record heads after a restore (`reconcile_after_restore`).

The first step makes each head's newest active ClickHouse record the head (one a key, or
one a writer for `pg_records.PER_WRITER`) and closes the head's other active records in a
ready `record.publish` job; a record with no key gets no head. The second copies the field
rows of the records a head holds. Neither step clears ClickHouse, which stays the
projection, and a row holding text Postgres cannot store stays there, logged and counted.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime
from itertools import groupby
from typing import Any

from server.core import mode_steps, pg
from server.core.datetimes import naive_utc_now_seconds
from server.erasure.domain.scopes import Unfinished
from server.memory.store import next_version, pg_records, records_copy

log = logging.getLogger("loom.memory.records_boot")


def _head_of(row: dict[str, Any]) -> tuple[str, ...]:
    return (row["org"], row["namespace"], *pg_records.head_key(row))


def heads_step(ch: Any, unfinished: Unfinished) -> mode_steps.Step:
    """The heads' pages. Every row is copied, an unfinished erasure's scope included
    (`unfinished` is unused): the resumed saga's `pg_records.delete` and
    `records.tombstone` remove its heads and its ClickHouse rows, while a key left out would
    keep its active records in the projection with no head, and a later write of the key
    would leave two."""
    del unfinished
    skipped = 0

    async def page(after: Any) -> mode_steps.Page:
        nonlocal skipped
        rows, last = await records_copy.copy_heads_page(
            None if after is None else json.loads(after), ch=ch
        )
        heads: list[dict[str, Any]] = []
        closed: list[dict[str, Any]] = []
        now = naive_utc_now_seconds()
        for key, group in groupby(rows, key=_head_of):
            newer, *older = group
            if not records_copy.storable_head(newer):
                skipped += 1
                log.warning(
                    "records copy: the head %r holds text Postgres cannot store; left in "
                    "ClickHouse",
                    key,
                )
                continue
            heads.append(newer)
            for row in older:
                # A job's index holds the record's user; the rest of its text is encoded.
                if pg.unstorable(row["user_id"]):
                    log.warning(
                        "records copy: record %s of the head %r is not closed: its user holds "
                        "text Postgres cannot store",
                        row["record_id"],
                        key,
                    )
                else:
                    closed.append(
                        pg_records.close(
                            row,
                            status="superseded",
                            close_at=newer["valid_at"] or newer["updated_at"],
                            version=next_version(),
                            now=now,
                        )
                    )
                newer = row
        if last is None and skipped:
            log.warning(
                "records copy: %d head(s) Postgres cannot store left in ClickHouse", skipped
            )

        async def insert(conn: Any) -> int:
            return await records_copy.copy_heads(conn, heads, closed)

        # JSON text inside the jsonb cursor, since jsonb refuses the escape of a NUL.
        return mode_steps.Page(insert, None if last is None else json.dumps(list(last)))

    return mode_steps.Step(page)


def fields_step(ch: Any, unfinished: Unfinished) -> mode_steps.Step:
    """The field rows' pages, after the heads': each field row of a record a head holds.
    `unfinished` is unused, as for the heads."""
    del unfinished
    skipped = 0

    async def page(after: Any) -> mode_steps.Page:
        nonlocal skipped
        rows, last = await records_copy.copy_fields_page(
            None if after is None else json.loads(after), ch=ch
        )
        kept = []
        for row in rows:
            if records_copy.storable_field(row):
                kept.append(row)
                continue
            skipped += 1
            log.warning(
                "record fields copy: the field %r of record %s holds text Postgres cannot "
                "store; left in ClickHouse",
                row["field_name"],
                row["record_id"],
            )
        if last is None and skipped:
            log.warning(
                "record fields copy: %d field row(s) Postgres cannot store left in ClickHouse",
                skipped,
            )

        async def insert(conn: Any) -> int:
            return await records_copy.copy_fields(conn, kept)

        return mode_steps.Page(insert, None if last is None else json.dumps(list(last)))

    return mode_steps.Step(page)


# The steps of this module, in the order they run (`boot.MODE_STEPS` holds them too).
STEPS = {"heads_copied:records": heads_step, "heads_copied:record_fields": fields_step}
# Keys per round of the reconcile: one Postgres read, two ClickHouse reads and one
# Postgres transaction.
_RECONCILE_KEYS = 1000  # not a setting: an operator command's page


async def reconcile_after_restore(after: datetime, *, apply: bool, ch: Any) -> tuple[int, int]:
    """`loom reconcile`, after the erasures ran again, over each key a head or a projection
    row was written for at or after `after`: a head the projection holds no active row of
    is sent again, and an active record no head holds is closed (`records_copy.republish`
    checks both again under the keys' record locks). Nothing is deleted. Under `apply` the
    copy steps run first when a restore undid them; a dry run of such a restore counts
    nothing. Returns the heads sent and the records closed (to send and to close, in a
    dry run)."""
    if apply:
        for name, make in STEPS.items():
            await mode_steps.run_once(name, make(ch, Unfinished()))
    elif await mode_steps.open_steps(list(STEPS)):
        return 0, 0
    keys = set(await records_copy.head_keys_since(after))
    projected = await records_copy.projection_keys_since(after, ch=ch)
    keys |= {k for k in projected if not pg.unstorable(list(k))}
    by_namespace: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for org, namespace, schema_name, memory_key in keys:
        by_namespace.setdefault((org, namespace), []).append((schema_name, memory_key))
    sent = closed = 0
    for (org, namespace), pairs in sorted(by_namespace.items()):
        pairs.sort()
        for start in range(0, len(pairs), _RECONCILE_KEYS):
            part = pairs[start : start + _RECONCILE_KEYS]
            heads = await records_copy.heads_of_keys(org, namespace, part)
            active, newest = await records_copy.projection_of_keys(org, namespace, part, ch=ch)
            stale, closing = _repairs(heads, active, newest)
            if not apply:
                sent, closed = sent + len(stale), closed + len(closing)
            elif stale or closing:
                raised, shut = await records_copy.republish(org, namespace, stale, closing)
                sent, closed = sent + raised, closed + shut
    return sent, closed


def _repairs(
    heads: dict[tuple[str, ...], pg_records.Prior],
    active: list[dict[str, Any]],
    newest: dict[str, int],
) -> tuple[list[tuple[pg_records.Prior, int]], list[tuple[dict[str, Any], str | None]]]:
    """The heads the projection holds no active row of, each with the newest version it
    holds of that record, and the closed versions of its active rows no head holds, each
    with the record id of the head it would have (`pg_records.head_key`; None for none),
    which the repair checks again under the key's lock."""
    shown = {str(r["record_id"]) for r in active}
    stale = [
        (head, newest.get(head.record["record_id"], 0))
        for head in heads.values()
        if head.record["record_id"] not in shown
    ]
    now = naive_utc_now_seconds()
    closing: list[tuple[dict[str, Any], str | None]] = []
    for row in active:
        head = heads.get(pg_records.head_key(row))
        if head is not None and str(row["record_id"]) == head.record["record_id"]:
            continue
        if head is None:
            closing.append((pg_records.closed_now(row), None))
            continue
        shut = pg_records.close(
            row,
            status="superseded",
            close_at=head.record["valid_at"] or head.record["updated_at"],
            version=next_version(),
            now=now,
        )
        closing.append((shut, head.record["record_id"]))
    return stale, closing
