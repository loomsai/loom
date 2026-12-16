"""Which active parts of a table lack a MATERIALIZED column or a text index.

A part written before an `ADD COLUMN ... MATERIALIZED` or an `ADD INDEX`
stores neither until a merge or a `MATERIALIZE` rewrites it.
`system.parts_columns` names the columns each part stores. No system table
names the skip indexes a part stores, so a text index is probed: looking up
a token no row holds drops every granule of a part that has the index and
keeps every granule of a part that lacks it, which `EXPLAIN indexes = 1`
reports as the parts the index selected. Pure: callers run the statements.
"""

from __future__ import annotations

import json
from typing import Any

# Alphabetic, so every tokenizer keeps it whole, and no word anyone writes.
PROBE_TOKEN = "qzxjvqzxjvnotaword"

# A patch part stores only the columns its UPDATE wrote, so it never stores a
# MATERIALIZED column and is left out.
PARTS_SQL = """
    SELECT partition_id, count() AS parts
    FROM system.parts
    WHERE active AND database = currentDatabase() AND table = {table:String}
      AND NOT startsWith(name, 'patch')
    GROUP BY partition_id
"""

COLUMN_PARTS_SQL = """
    SELECT partition_id, column, count() AS parts
    FROM system.parts_columns
    WHERE active AND database = currentDatabase() AND table = {table:String}
      AND NOT startsWith(name, 'patch')
      AND column IN {columns:Array(String)}
    GROUP BY partition_id, column
"""

TEXT_INDEXES_SQL = """
    SELECT name, expr
    FROM system.data_skipping_indices
    WHERE database = currentDatabase() AND table = {table:String} AND type = 'text'
"""


def index_probe_sql(table: str, expr: str, *, in_partition: bool) -> str:
    """EXPLAIN of a lookup no row matches through the text index on `expr`,
    over the whole table or, with `in_partition`, over `{partition:String}`.
    `table` and `expr` are never request input."""
    where = "_partition_id = {partition:String} AND " if in_partition else ""
    return (
        f"EXPLAIN json = 1, indexes = 1 SELECT 1 FROM {table} "
        f"WHERE {where}hasAnyTokens({expr}, ['{PROBE_TOKEN}'])"
    )


def parts_lacking_index(explain: str, index: str) -> int:
    """How many parts the probe's plan kept after `index`: the parts without
    it. A plan that reads no part answers 0; one that never consulted the
    index counts every part it reads."""
    lacking = 0
    for node in _reads(json.loads(explain)):
        steps = node.get("Indexes") or []
        skip = [s for s in steps if s.get("Type") == "Skip" and s.get("Name") == index]
        if skip:
            lacking += int(skip[-1].get("Selected Parts", 0))
        elif steps:
            lacking += int(steps[-1].get("Selected Parts", 0))
    return lacking


def columns_missing(
    parts: dict[str, int], column_parts: list[tuple[str, str, int]], columns: list[str]
) -> dict[str, list[str]]:
    """partition -> the `columns` some of its active parts do not store, from
    the rows of PARTS_SQL (as partition -> parts) and COLUMN_PARTS_SQL."""
    stored = {(p, c): int(n) for p, c, n in column_parts}
    out: dict[str, list[str]] = {}
    for partition, n in parts.items():
        missing = [c for c in columns if stored.get((partition, c), 0) < n]
        if missing:
            out[partition] = missing
    return out


def _reads(plan: Any) -> list[dict[str, Any]]:
    """Every plan node that reads a table, from EXPLAIN json = 1's output."""
    found: list[dict[str, Any]] = []
    stack = [p["Plan"] for p in plan] if isinstance(plan, list) else [plan]
    while stack:
        node = stack.pop()
        if "Indexes" in node:
            found.append(node)
        stack.extend(node.get("Plans") or [])
    return found
