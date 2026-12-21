"""The migration runner's step that decides whether merges of `loom.chunks` build its two
text indexes, from `knowledge_text_index_merges`.

A merge builds every skip index of the parts it writes unless the table names the index
in `exclude_materialize_skip_indexes_on_merge`. By default `chunks` names both text
indexes, so inserted parts carry them and merged parts do not, and a literal read scans
the merged parts. With the setting on, the table names neither and merges keep both. The
two indexes are one decision: a merge that cannot build one of them fails every merge
of the table. The step adds or removes only these two names, so an exclusion of another
index stays through every run.

`apply` runs after the files on every run of `loom migrate`. A run that is not dry sends
one `MODIFY SETTING` when the table's value differs from the wanted one and nothing
otherwise; a dry run prints that statement and sends nothing. It never sends a
`MATERIALIZE`: merged parts written before the change are built out of band
(`scripts/ops/materialize_partitions.py`).
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Callable
from typing import Any

from server.core.errors import caller_text
from server.core.table_settings import ENGINE_SQL, engine_params, own_setting
from server.settings import settings

TABLE = "loom.chunks"
# Each text index of `loom.chunks` and the column it indexes.
CHUNKS_TEXT_INDEXES = {"content_text": "content_lc", "context_text": "context_lc"}
_SETTING = "exclude_materialize_skip_indexes_on_merge"


def current(engine_full: str) -> str:
    """The exclusion a `system.tables.engine_full` names; '' when it names none."""
    return own_setting(engine_full, _SETTING) or ""


def wanted(value: str) -> str:
    """`value`, the table's exclusion, with the text indexes as
    `knowledge_text_index_merges` asks: neither when merges keep them, both otherwise.
    Every other index it names stays, in its place."""
    names = [name.strip() for name in value.split(",") if name.strip()]
    if settings.knowledge_text_index_merges:
        return ",".join(name for name in names if name not in CHUNKS_TEXT_INDEXES)
    return ",".join([*names, *(name for name in CHUNKS_TEXT_INDEXES if name not in names)])


def statement(value: str) -> str:
    """The `ALTER` that sets the exclusion to `value`, index names `wanted` gave."""
    return f"ALTER TABLE {TABLE} MODIFY SETTING {_SETTING} = '{value}'"


def line() -> str:
    """What the wanted value does, as `loom migrate` prints it."""
    if settings.knowledge_text_index_merges:
        return "merges keep the text indexes (knowledge_text_index_merges)"
    return "merges leave out the text indexes (knowledge_text_index_merges off)"


def pending(ch: Any) -> str | None:
    """The `ALTER` this run would send, or None when the table holds the wanted value or
    does not exist yet (a run with `--target` below the table's file)."""
    rows = ch.query(ENGINE_SQL, parameters=engine_params(TABLE)).result_rows
    if not rows:
        return None
    value = current(str(rows[0][0]))
    want = wanted(value)
    return None if want == value else statement(want)


def apply(ch: Any, alter_settings: Callable[[str], dict[str, int]], *, dry: bool = False) -> int:
    """0 when the table holds the wanted value, after setting it when it differed; 1,
    with a line naming `knowledge_text_index_merges`, when the read or the `ALTER`
    fails. `alter_settings` gives the wait settings of the `ALTER`. A `dry` run prints
    the `ALTER` it would send and sends nothing."""
    try:
        stmt = pending(ch)
        if stmt is None:
            return 0
        if dry:
            print(f"  → would send: {stmt}")
            return 0
        ch.command(stmt, settings=alter_settings(stmt))
        print(f"  ✓ {TABLE}: {line()}")
    except Exception as e:  # noqa: BLE001 — a failed step ends the run with a message
        logging.getLogger(__name__).error("chunks merge setting not applied: %s", e)
        print(
            "  ✗ chunks merge setting not applied (knowledge_text_index_merges): " + caller_text(e),
            file=sys.stderr,
        )
        return 1
    return 0
