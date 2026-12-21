"""`memory_heads` finds the heads that hold some memory ids. Under FINAL a skip index on
`memory_id` widens to every granule of every part whose sort-key range overlaps the match,
most of the table, so the statement reads FINAL only at the keys the ids sit at, found
without FINAL (`final_reads.keyed_by_index`). It answers what a plain `FINAL WHERE
memory_id IN` answers, and on clickhouse-local reads a fraction of its bytes. In the second
test the head of "moved" holds another id now, and "other" is another org's."""

from __future__ import annotations

from typing import Any

import pytest

from server.memory.store import code_links as store
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, bytes_read, ddl

KEYS = "org, namespace, agent, user_id, session_id, memory_key"
PLAIN = store._HEADS + "WHERE org = {org:String} AND memory_id IN {ids:Array(UUID)}"


class _Recorded:
    """A client that records each statement and its parameters and returns no row."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {})))
        return []


def _id(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


async def _statement(ids: list[str]) -> tuple[str, dict[str, Any]]:
    ch = _Recorded()
    await store.memory_heads("o", ids, ch=ch)  # type: ignore[arg-type]
    (call,) = ch.calls
    return call


async def test_the_heads_are_read_final_at_the_keys_the_ids_sit_at() -> None:
    sql, params = await _statement([_id(2), _id(1), _id(2)])
    assert "FROM loom.memory FINAL" in sql
    assert f"AND ({KEYS}) IN (SELECT {KEYS} FROM loom.memory WHERE org = {{org:String}}" in sql
    assert sql.count("memory_id IN {ids:Array(UUID)}") == 2
    assert params == {"org": "o", "ids": [_id(1), _id(2)]}


def _row(
    key: str, mid: str, version: int, value: str, tombstoned: bool = False, org: str = "o"
) -> str:
    return (
        f"('{org}', 'n', 'a', '-', '-', '{key}', '{mid}', '\"{value}\"', "
        f"{'toDateTime(1767225600)' if tombstoned else 'NULL'}, {version})"
    )


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_it_answers_what_a_plain_final_read_of_the_ids_answers() -> None:
    insert = (
        "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
        "memory_id, value, tombstoned_at, version) VALUES "
        + ", ".join(
            [
                _row("stable", _id(3), 1, "v1"),
                _row("stable", _id(3), 2, "v2"),
                _row("moved", _id(1), 1, "old"),
                _row("moved", _id(2), 2, "new"),
                _row("gone", _id(4), 1, "live"),
                _row("gone", _id(4), 2, "deleted", tombstoned=True),
                _row("other", _id(5), 1, "elsewhere", org="p"),
            ]
        )
    )
    ch = LocalCH(ddl("memory"), insert)
    ids = [_id(n) for n in (1, 3, 4, 5, 6)]
    heads = await store.memory_heads("o", ids, ch=ch)  # type: ignore[arg-type]
    plain = await ch.query_all(PLAIN, {"org": "o", "ids": sorted(ids)})
    by_key = {h["memory_key"]: h for h in heads}
    assert sorted(by_key) == ["gone", "stable"]
    assert by_key["stable"]["value"] == '"v2"' and by_key["gone"]["tombstoned_at"] is not None
    shown = ("memory_key", "mid", "value", "tombstoned_at", "memory_type")
    assert sorted([{c: h[c] for c in shown} for h in heads], key=str) == sorted(
        [{c: h[c] for c in shown} for h in plain], key=str
    )


def _seed() -> list[str]:
    """24,000 rows in four parts whose keys interleave, so the parts' sort-key ranges
    overlap, as the parts of a table written over time do."""
    return [
        ddl("memory"),
        *(
            "INSERT INTO loom.memory (org, namespace, agent, user_id, session_id, memory_key, "
            "memory_id, value, version) SELECT 'o', 'n', 'a', '-', '-', "
            f"concat('k', lpad(toString(number * 4 + {part}), 6, '0')), "
            f"toUUID(concat('00000000-0000-0000-0000-', lpad(toString(number * 4 + {part}), 12, '0'))), "
            "repeat('x', 200), 1 FROM numbers(6000)"
            for part in range(4)
        ),
    ]


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_it_reads_a_fraction_of_the_bytes_a_plain_final_read_does() -> None:
    ids = [_id(17), _id(9001), _id(23999)]
    sql, params = await _statement(ids)
    keyed = bytes_read(_seed(), sql, params)
    plain = bytes_read(_seed(), PLAIN, params)
    assert 0 < keyed * 5 < plain, (keyed, plain)
