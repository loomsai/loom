"""The erasure predicates over the receipt stores are served by their `_lc` bloom
indexes: each term compares a lower-cased column with `IN`, the form those indexes on the
lower-cased expressions skip granules for. Checked with the plan of a count over many
granules, in clickhouse-local with each table as schema.sql has it (a smaller granule, so
a few thousand rows span hundreds).

A defect these fail on: a term rewritten as `has(spellings, lowerUTF8(col))` or on the
raw column, which reads every granule of the org, or a projection on a table whose
erasure deletes are lightweight.
"""

from __future__ import annotations

import re
from datetime import datetime

import pytest

from server.erasure.store.predicates import (
    RECEIPT_READER,
    RECEIPT_READER_UP_TO,
    SPEAKER_RECEIPT_SQL,
)
from tests.unit.clickhouse_local import CLICKHOUSE, ddl, run

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")

TABLES = ("read_receipts", "read_receipts_private")
READER_INDEXES = {
    "person_lc_bloom_idx",
    "actor_lc_bloom_idx",
    "user_id_lc_bloom_idx",
    "audience_lc_bloom_idx",
}


def _setup(table: str) -> list[str]:
    created = ddl(table).replace("index_granularity = 8192", "index_granularity = 64")
    return [
        created,
        f"INSERT INTO loom.{table} (org, namespace, kind, item_key, operation, actor,"
        " user_id, person, audience) SELECT 'acme', 'a', 'memory', toString(number),"
        " 'memory.search', concat('u', toString(number), '@acme.com'),"
        " concat('w', toString(number)), if(number % 997 = 0, 'unmapped:U1', ''),"
        " [concat('user:v', toString(number), '@acme.com')] FROM numbers(20000)",
    ]


def _plan(table: str, where: str, params: dict[str, object]) -> str:
    rows = run(
        _setup(table),
        f"EXPLAIN indexes = 1 SELECT count() FROM loom.{table} WHERE org = 'acme' AND {where}",
        params,
    )
    return "\n".join(r["explain"] for r in rows)


def _skips(plan: str) -> tuple[set[str], int, int]:
    """(the skip indexes the plan names, granules after them, granules of the part)."""
    names = set(re.findall(r"Name: (\w+)", plan))
    combined = plan.split("<Combined skip indexes>", 1)[1]
    kept, total = re.search(r"Granules: (\d+)/(\d+)", combined).groups()  # type: ignore[union-attr]
    return names, int(kept), int(total)


@pytest.mark.parametrize("table", TABLES)
@pytest.mark.parametrize(
    ("where", "params"),
    [
        (RECEIPT_READER, {"spellings": ["u5@acme.com"]}),
        (
            RECEIPT_READER_UP_TO,
            {"spellings": ["u5@acme.com"], "recorded_at": datetime(2100, 1, 1)},
        ),
    ],
)
def test_a_user_erasure_reads_only_the_granules_its_indexes_keep(
    table: str, where: str, params: dict[str, object]
) -> None:
    names, kept, total = _skips(_plan(table, where, params))
    assert READER_INDEXES <= names
    assert kept < total / 10


@pytest.mark.parametrize("table", TABLES)
def test_a_person_erasure_reads_only_the_granules_its_indexes_keep(table: str) -> None:
    names, kept, total = _skips(_plan(table, SPEAKER_RECEIPT_SQL, {"sp": ["unmapped:u1"]}))
    assert READER_INDEXES <= names
    assert kept < total / 5


@pytest.mark.parametrize("table", TABLES)
def test_no_receipt_table_carries_a_projection(table: str) -> None:
    [row] = run(
        [ddl(table)],
        f"SELECT create_table_query FROM system.tables WHERE database = 'loom' AND name = '{table}'",
    )
    assert "PROJECTION" not in row["create_table_query"]
