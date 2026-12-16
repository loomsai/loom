"""Which vector reads the codes flag actually helps.

`vector_search_use_quantized_codes = 1` turns an `ORDER BY <distance> LIMIT k`
scan into a codes-first shortlist of `k x vector_search_index_fetch_multiplier`
rows plus a full-precision rescore — but only when two things hold for the
table the statement reads:

1. the vector column carries a `Quantized(...)` codec. On a plain column the
   flag is a measured no-op (code_summaries: 614.6 MiB read either way),
   so sending it only makes the SQL claim a read it does not do;
2. the table has no active patch part. ClickHouse skips the lazy rescore
   under a patch part (ClickHouse issue #119885) and the flag then reads
   MORE than a plain scan: loom.chunks with one patch part 380 vs 358 MiB,
   memory_embeddings 304 vs 177 ms.

This module holds both facts per table, read from `system.columns` and
`system.parts` in one statement, and refreshes them in the background every
`vector_codes_state_probe_seconds`. `codes_apply(table, column)` is what
`search_settings.vector_search_settings(table=...)` asks.

The same read records the width each coded column was created at, which the
write guards check (`refuse_width`, `refuse_other_widths`): ClickHouse refuses
a whole insert that carries a vector of another width. A write that embeds
reads again first when the reading is older than FRESH_READING_S (refreshed
in the background from REFRESH_AHEAD_S, so a steady writer rarely waits), and
a write is refused only on a reading under REFUSAL_READING_S old.

A failed probe keeps the previous reading. A table never read (never probed,
or every probe failed) answers "apply": the flag is right on every coded,
patch-free table, and the cost of sending it to a patched one (a few percent)
is far below the cost of withholding it from a patch-free one (several times
the bytes read). The main fact leg keeps its own stricter gate
(`patch_parts.fact_codes_first`).
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from server.core.ch_names import database
from server.core.schema.vector_codec_ddl import (
    CODEC_SETTINGS_SQL,
    CODED_TABLES,
    CodecSettings,
    codec_width,
)
from server.core.vectors.code_tables import vector_dim_for_table

log = logging.getLogger(__name__)

# Each coded vector column, with its codec and its table's active patch parts.
CODED_COLUMNS_SQL = """
SELECT c.table AS table, c.name AS name, c.compression_codec AS compression_codec,
       p.patch_parts AS patch_parts
FROM system.columns AS c
LEFT JOIN (
    SELECT table, countIf(startsWith(name, 'patch')) AS patch_parts
    FROM system.parts
    WHERE database = {db:String} AND active AND table IN (
        SELECT table FROM system.columns
        WHERE database = {db:String} AND compression_codec LIKE '%Quantized(%'
    )
    GROUP BY table
) AS p ON p.table = c.table
WHERE c.database = {db:String} AND c.compression_codec LIKE '%Quantized(%'
"""


@dataclass
class _State:
    # "loom.table.column" of every coded vector column; None = never read.
    coded: frozenset[str] | None = None
    # coded column -> the vector width its codec fixes; a write of any other length fails
    widths: dict[str, int] = field(default_factory=dict)
    # monotonic start of the probe the reading came from; None = never probed
    probed_at: float | None = None
    # whether a coded column can be created here at all; None = not asked yet
    codec_available: bool | None = None
    ch: Any = None
    # the latest probe task, and when it started
    refresh: asyncio.Task[Any] | None = None
    refresh_started: float | None = None
    # the probe a code-190 refusal started, and that refusal's time; later
    # refusals share it while it runs
    refusal_probe: asyncio.Task[Any] | None = None
    refusal_probe_started: float = 0.0


_state = _State()


def _qualify(table: str) -> str:
    return table if "." in table else f"loom.{table}"


def reset() -> None:
    """Test seam."""
    global _state
    _state = _State()


def set_coded(columns: set[str] | frozenset[str] | None) -> None:
    """Test seam and probe sink: qualified `db.table.column` names."""
    _state.coded = None if columns is None else frozenset(columns)


def coded_columns() -> frozenset[str] | None:
    return _state.coded


def _table(column: str) -> str:
    return column.rsplit(".", 1)[0]


def written_by_served_model(table: str) -> bool:
    """One of Loom's own coded tables that no label routes elsewhere: the served
    model writes it, and a model change rebuilds it at the new width."""
    table = _qualify(table)
    return table.split(".", 1)[1] in CODED_TABLES and not vector_dim_for_table(table)


def stored_width(table: str, column: str) -> int | None:
    """The width `table.column` was coded at; None when plain or never probed."""
    return _state.widths.get(f"{_qualify(table)}.{column}")


async def served_model_writes_coded() -> bool:
    """Whether a coded column takes the served model's writes, so a model change
    must pick a width the codec can encode. Without any reading (ClickHouse did
    not answer) it says yes unless no coded column can be created here."""
    await _reading_since(time.monotonic() - _ttl())
    if _state.probed_at is None:
        return _state.codec_available is not False
    return any(written_by_served_model(_table(c)) for c in _state.widths)


def width_mismatches(served: int) -> dict[str, tuple[int, int]]:
    """Serving columns whose width differs from what their writes carry, as
    column -> (stored, written): a routed label's width, or the served model's.
    Other tables (rebuild staging, backups) take no writes."""
    out: dict[str, tuple[int, int]] = {}
    for column, stored in _state.widths.items():
        written = vector_dim_for_table(_table(column)) or (
            served if written_by_served_model(_table(column)) else 0
        )
        if written and stored != written:
            out[column] = (stored, written)
    return out


def _refuse(column: str, stored: int, written: int) -> None:
    from server.core.errors import CodedWidthMismatchError

    raise CodedWidthMismatchError(
        f"{column} stores {stored}-dim vectors and this write carries {written}; "
        "/v1/health says how to fix it",
        column=column,
        stored=stored,
        written=written,
    )


def _coded_of(table: str) -> list[tuple[str, str, int]]:
    """(qualified column, column name, stored width) of `table`'s coded columns,
    as the write guards read them; a stale reading is refreshed in the background,
    as for reads, so a process that only writes sees a rebuild too."""
    _maybe_refresh()
    prefix = f"{_qualify(table)}."
    return [(c, c[len(prefix) :], w) for c, w in _state.widths.items() if c.startswith(prefix)]


# A write that embeds reads again first when the reading is older than this,
# apart from the background probe interval, which only refreshes reads' facts.
FRESH_READING_S = 5.0
# Past this age a write that embeds starts that read in the background, so a
# steady writer finds the next reading ready instead of waiting for it.
REFRESH_AHEAD_S = 4.0
# A write is refused only on a reading at most this old when it is judged.
REFUSAL_READING_S = 1.0


async def refuse_other_widths(table: str, rows: list[dict[str, Any]]) -> None:
    """Raise CodedWidthMismatchError when a row carries a vector its coded column
    cannot take; ClickHouse would fail the whole insert with code 190."""
    await _refuse_if(lambda: _row_mismatch(table, rows))


async def refuse_width(table: str, dim: int) -> None:
    """The same check for a write whose vectors will be `dim` wide, made before
    any part of it is written, against a reading no older than FRESH_READING_S.
    That narrows, not closes, the window in which a table rebuilt outside Loom
    takes half a write: its version row lands and its vectors are refused."""
    if _state.codec_available is not False:
        _refresh_ahead()
        await _reading_since(time.monotonic() - FRESH_READING_S)
    await _refuse_if(lambda: _width_mismatch(table, dim))


def _refresh_ahead() -> None:
    """Start a background probe once the reading is REFRESH_AHEAD_S old, unless one
    started on this loop since then (in flight, or failed: retried no more often)."""
    probed_at = _state.probed_at
    if _state.ch is not None and probed_at is not None:
        if time.monotonic() - probed_at >= REFRESH_AHEAD_S:
            _start_refresh(since=probed_at + REFRESH_AHEAD_S)


async def refuse_on_fresh_widths(table: str, rows: list[dict[str, Any]], since: float) -> None:
    """After ClickHouse refused `rows` with code 190 at monotonic `since`: read
    the widths with a probe started after a refusal (one that started earlier
    may predate the rebuild), and refuse by name a vector the table no longer
    takes. Refusals that arrive while another refusal's probe runs share it, so
    a burst of them costs one probe; the inserts after it are judged by that
    reading before they reach ClickHouse."""
    shared = _state.refusal_probe
    if shared is not None and not shared.done():
        # The shared probe may predate this refusal's rebuild (two rebuilds within one
        # probe); then this insert keeps ClickHouse's raw 190 instead of the named error.
        since = min(since, _state.refusal_probe_started)
    elif _state.ch is not None:
        _state.refusal_probe, _state.refusal_probe_started = _start_refresh(since=since), since
    if await _reading_since(since) and (found := _row_mismatch(table, rows)) is not None:
        _refuse(*found)


def _row_mismatch(table: str, rows: list[dict[str, Any]]) -> tuple[str, int, int] | None:
    for column, name, stored in _coded_of(table):
        for row in rows:
            vector = row.get(name)
            if vector is not None and len(vector) and len(vector) != stored:
                return column, stored, len(vector)
    return None


def _width_mismatch(table: str, dim: int) -> tuple[str, int, int] | None:
    for column, _, stored in _coded_of(table):
        if stored != dim:
            return column, stored, dim
    return None


async def _refuse_if(mismatch: Callable[[], tuple[str, int, int] | None]) -> None:
    """Refuse on a mismatch only when a recent reading confirms it; without one
    (ClickHouse did not answer), ClickHouse judges the write itself."""
    if mismatch() is None:
        return
    if await _reading_since(time.monotonic() - REFUSAL_READING_S) and (found := mismatch()):
        _refuse(*found)


async def _reading_since(t: float) -> bool:
    """Wait for a reading whose probe started at or after monotonic time `t`:
    the current one, the probe in flight, or a new one; concurrent writers wait
    on one probe, and a probe that failed on this loop since `t` is not retried.
    False when no such reading came. A process with no client has only the
    reading it was given."""
    if _state.ch is None:
        return True
    if _state.probed_at is None or _state.probed_at < t:
        await asyncio.shield(_start_refresh(since=t))
    return _state.probed_at is not None and _state.probed_at >= t


def is_coded(table: str, column: str) -> bool | None:
    """True / False from the last probe; None when never probed."""
    if _state.coded is None:
        return None
    return f"{_qualify(table)}.{column}" in _state.coded


def codes_apply(table: str, column: str = "embedding") -> bool:
    """Whether the codes flag pays on this read (the module docstring's rule).
    Kicks a background refresh when the reading is older than the TTL."""
    _maybe_refresh()
    from server.core.vectors import patch_parts

    full = _qualify(table)
    if is_coded(full, column) is False:
        return False
    patches = patch_parts.last_reading(full)
    return not (patches is not None and patches > 0)


async def probe(ch: Any) -> None:
    """Read both facts once. A failed read publishes nothing, and neither does a
    probe that a later-started one has answered before: each answer is applied
    together with its start time."""
    from server.core.vectors import patch_parts

    started = time.monotonic()
    _state.ch = ch
    if _state.codec_available is None:
        _state.codec_available = await _has_codec(ch)
    try:
        rows = await ch.query_all(CODED_COLUMNS_SQL, {"db": database()})
    except Exception as e:  # noqa: BLE001 — advisory; the previous reading stands
        log.info("coded-column probe failed: %s", str(e)[:160])
        return
    if _state.probed_at is not None and _state.probed_at > started:
        return
    _state.probed_at = started
    set_coded({f"loom.{r['table']}.{r['name']}" for r in rows})
    _state.widths = {
        f"loom.{r['table']}.{r['name']}": width
        for r in rows
        if (width := codec_width(str(r.get("compression_codec") or ""))) is not None
    }
    for r in rows:
        # a coded table with no active part at all has no patch part
        patch_parts.set_reading(int(r.get("patch_parts") or 0), f"loom.{r['table']}")


async def _has_codec(ch: Any) -> bool | None:
    """Whether a coded column can be created here: the server knows the
    Quantized codec (26.8 or later) and this user can have it on
    (`CodecSettings.codec`; ClickHouse Cloud holds it read-only until the
    operator enables it for the service). None when the question failed, so the
    next probe asks again. A "no" stands until a restart: a server upgraded or a
    setting enabled under Loom has no coded table until a rebuild."""
    try:
        rows = await ch.query_all(CODEC_SETTINGS_SQL)
    except Exception as e:  # noqa: BLE001 — advisory; asked again on the next probe
        log.info("codec probe failed: %s", str(e)[:160])
        return None
    return CodecSettings.from_rows(rows).codec


async def ensure_probed(ch: Any, *, reread: bool = False) -> None:
    """Probe what this process has not probed yet: the replica check (does
    every replica know the setting name) and this module's two facts, those
    again with `reread`.
    `CHClient.connect()` calls it, so every process that talks to ClickHouse —
    server, workers, a CLI, a bench importing the services — builds the same
    vector reads; a process that skipped the probe would send every chunk read
    without the codes flag. Never raises."""
    from server.core.vectors import quantized_setting

    try:
        if quantized_setting.quantized_codes_state() is None:
            await quantized_setting.probe_vector_search_settings(ch)
        if reread or _state.probed_at is None:
            await probe(ch)
    except Exception as e:  # noqa: BLE001 — a probe must never fail a connect
        log.info("vector read-state probe failed: %s", str(e)[:160])


def _ttl() -> float:
    from server.settings import settings

    return float(settings.vector_codes_state_probe_seconds)


def _maybe_refresh() -> None:
    """Schedule one background re-probe when the reading is stale. Only in a
    process that probed once (it holds a client) and has a running loop; a
    statement is never delayed by it."""
    now = time.monotonic()
    if _state.ch is None or (_state.probed_at is not None and now - _state.probed_at < _ttl()):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    # a probe of this loop started within a TTL: in flight, or failed lately
    refresh, started = _state.refresh, _state.refresh_started
    if (
        refresh is not None
        and refresh.get_loop() is loop
        and started is not None
        and now - started < _ttl()
    ):
        return
    _start_refresh(since=now)


def _start_refresh(*, since: float) -> asyncio.Task[Any]:
    """The latest probe when it started at or after `since` on this loop (in flight,
    done or failed), else a new one. A probe of another loop is never handed out: a
    loop that closed cancelled it, and awaiting it would cancel the caller."""
    refresh = _state.refresh
    if (
        refresh is None
        or refresh.get_loop() is not asyncio.get_running_loop()
        or _state.refresh_started is None
        or _state.refresh_started < since
    ):
        from server.core.background import detached_task, register_deferred_task

        _state.refresh_started = time.monotonic()
        # Process work a statement happened to trigger: its system-table reads
        # carry their own tag, not the request's.
        task = detached_task(_reprobe(_state.ch), name="vector-codes-reprobe")
        refresh = _state.refresh = register_deferred_task(task)
    return refresh


async def _reprobe(ch: Any) -> None:
    from server.core.ch import set_query_tag

    set_query_tag("vector_codes_state.reprobe")
    await probe(ch)


__all__ = [
    "CODED_COLUMNS_SQL",
    "codes_apply",
    "coded_columns",
    "served_model_writes_coded",
    "stored_width",
    "width_mismatches",
    "written_by_served_model",
    "ensure_probed",
    "is_coded",
    "probe",
    "refuse_on_fresh_widths",
    "refuse_other_widths",
    "refuse_width",
    "reset",
    "set_coded",
]
