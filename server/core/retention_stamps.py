"""The retention stamps every row of a table under namespace retention carries.

A row of these tables stores the retention its namespace set (`retention_days`,
`warm_days`) and its org's default (`org_retention_days`) at the moment it was written,
so a table TTL can read the row's own value instead of naming every namespace.
`ch.insert` calls the stamper `server/wiring.py` registers before each batch into one of
these tables; the stamper overwrites the three columns from each row's own
(org, namespace), so a row copied from another scope carries its target's values. Core
never reads the namespace directory itself: identity fills the seam.
"""

from __future__ import annotations

import contextvars
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, NamedTuple

from server.core.ch_names import logical, split_table
from server.core.errors import BackendUnavailableError

STAMPED_TABLES: frozenset[str] = frozenset(
    {
        "loom.agent_events",
        "loom.agent_events_private",
        "loom.memory",
        "loom.memory_versions",
        "loom.memory_embeddings",
        "loom.memory_vectors",
        "loom.conversations",
        "loom.chunks",
        "loom.documents",
    }
)

STAMP_COLUMNS: tuple[str, ...] = ("retention_days", "org_retention_days", "warm_days")

# What a retention change time (`loom.namespaces.retention_changed_at`) reads before any.
EPOCH = datetime(1970, 1, 1)


def read_time(value: Any) -> datetime:
    """A time column of the retention tables as read: naive UTC, EPOCH for none."""
    return value.replace(tzinfo=None) if isinstance(value, datetime) else EPOCH


# A stamp no namespace.register value reaches (it caps retention_days at 36,500): forever.
FOREVER_DAYS = 65535  # not a setting: the largest UInt16, read as forever by every clause

# Bytes a retention statement renders to, bound values included: under ClickHouse's
# default 256 KiB max_query_size whatever the server's own.
STATEMENT_BYTES = 196_608  # not a setting: follows ClickHouse's default max_query_size

# (client, table, rows): sets STAMP_COLUMNS on every row and answers the monotonic time
# the oldest stamp it used was read at, or raises.
RowStamper = Callable[[Any, str, list[dict[str, Any]]], Awaitable[float]]

# The monotonic time by which the batch being inserted must start its attempt.
_SEND_BY: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "loom_retention_send_by", default=None
)

_stamper: RowStamper | None = None


class _Ahead(NamedTuple):
    """The stamps `read_ahead` read for its block, by (org, namespace), and the time its
    inserts' attempts must start by."""

    stamps: dict[tuple[str, str], dict[str, Any]]
    send_by: float | None


_AHEAD: contextvars.ContextVar[_Ahead | None] = contextvars.ContextVar(
    "loom_retention_stamps_ahead", default=None
)


def set_row_stamper(fn: RowStamper) -> None:
    global _stamper
    _stamper = fn


def stamped(table: str) -> bool:
    db, name = split_table(table)
    return f"{logical(db)}.{name}" in STAMPED_TABLES


def cache_cap_s() -> int:
    """The longest a writer may keep a stamp, which the restamp's eligibility delay
    counts."""
    from server.settings.catalog import retention_cache_cap_s

    return retention_cache_cap_s()


def row_key(row: Mapping[str, Any]) -> tuple[str, str]:
    """A row's (org, namespace), each '' when it has none."""
    return (str(row.get("org") or ""), str(row.get("namespace") or ""))


@asynccontextmanager
async def read_ahead(ch: Any, rows: Sequence[Mapping[str, Any]]) -> AsyncIterator[None]:
    """Read the stamps of `rows`' namespaces now, and stamp the block's inserts of those
    namespaces from that read. For a block that holds a pooled Postgres connection through
    its inserts (`server.memory.store.refusals.publication`): the stamper reads Postgres,
    and a read inside the block waits for a second connection, which as many such blocks
    as the pool has connections never get. Their attempts start by that read plus the
    cap, as from any read (`refuse_late_send`)."""
    probes: list[dict[str, Any]] = [
        {"org": o, "namespace": n} for o, n in {row_key(r) for r in rows}
    ]
    send_by = await stamp_rows(ch, "loom.memory", probes)
    # What the stamper set on each probe: the three columns (the unit tests' stamper sets
    # none).
    stamps = {row_key(p): {c: p[c] for c in STAMP_COLUMNS if c in p} for p in probes}
    token = _AHEAD.set(_Ahead(stamps, send_by))
    try:
        yield
    finally:
        _AHEAD.reset(token)


async def stamp_rows(ch: Any, table: str, rows: list[dict[str, Any]]) -> float | None:
    """Stamp `rows` bound for `table`; nothing for a table outside STAMPED_TABLES.
    Answers the latest monotonic time an attempt to insert them may start at (None
    when nothing was stamped, or on a ClickHouse-only deployment). Inside `read_ahead`,
    rows of the namespaces it read take its stamps and its time. Raises when no stamper
    is registered: a row stamped 0 would follow the table default, which can delete it
    sooner than its namespace asked."""
    if not rows or not stamped(table):
        return None
    ahead = _AHEAD.get()
    if ahead is not None and all(row_key(r) in ahead.stamps for r in rows):
        for row in rows:
            row.update(ahead.stamps[row_key(row)])
        return ahead.send_by
    if _stamper is None:
        raise RuntimeError(f"{table}: no retention stamper is registered (server.wiring.wire)")
    read_at = await _stamper(ch, table, rows)
    from server.core import pg

    # Only the ClickHouse + Postgres mode restamps rows, which counts on the deadline.
    return read_at + cache_cap_s() if pg.enabled() else None


def send_by(deadline: float | None) -> contextvars.Token[float | None]:
    """Inside the insert that stamped its rows: the time its attempts must start by."""
    return _SEND_BY.set(deadline)


def reset_send_by(token: contextvars.Token[float | None]) -> None:
    _SEND_BY.reset(token)


def refuse_late_send(table: str) -> None:
    """Raise a retryable error when the batch's stamps were read longer ago than a
    writer may keep them: the restamp of a change counts on every row stamped from an
    older value having landed by the change plus the cap and one insert's deadline."""
    deadline = _SEND_BY.get()
    if deadline is not None and time.monotonic() > deadline:
        raise BackendUnavailableError(
            f"{table}: the retention stamps of this batch are too old to send; retry"
        )


__all__ = [
    "EPOCH",
    "FOREVER_DAYS",
    "STAMPED_TABLES",
    "STAMP_COLUMNS",
    "STATEMENT_BYTES",
    "cache_cap_s",
    "read_ahead",
    "read_time",
    "refuse_late_send",
    "reset_send_by",
    "row_key",
    "send_by",
    "set_row_stamper",
    "stamp_rows",
    "stamped",
]
