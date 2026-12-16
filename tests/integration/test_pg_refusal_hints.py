"""The 'unmarked' hint rows of loom.memory_refusals on a real Postgres: the backfill
migration and the table's writer give each literal longer than ANCHOR without its
'anchored' mark one hint, a copy of the literal's row under kind 'unmarked', and give
none to a marked or short literal; an instance export leaves the hints out."""

from __future__ import annotations

import gzip
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server.cli.instance_bundle import BundleWriter
from server.cli.instance_export import _deletion_refusals
from server.core import pg
from server.memory.domain import refusals as domain
from server.memory.store import refusals
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

BACKFILL = (
    Path(__file__).resolve().parents[2]
    / "schemas"
    / "pg_migrations"
    / "031_memory_refusals_unmarked.sql"
)
LONG = domain.ANCHOR + 4
COLUMNS = (
    "org",
    "namespace",
    "agent",
    "user_id",
    "session_id",
    "scope_kind",
    "scope_value",
    "actor",
    "source_class",
    "kind",
    "units",
    "digest",
    "created_at",
)


@pytest.fixture
async def conn() -> AsyncIterator[Any]:
    import asyncpg

    async with own_database() as dsn:
        c = await asyncpg.connect(dsn)
        try:
            await pg.init_connection(c)
            yield c
        finally:
            await c.close()


def _row(kind: str, units: int, digest: str, user: str = "u1") -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": "ns",
        "agent": "a",
        "user_id": user,
        "session_id": "s",
        "scope_kind": "identity",
        "scope_value": "ns",
        "actor": "user:u1",
        "source_class": "imported",
        "kind": kind,
        "units": units,
        "digest": digest,
        "created_at": datetime(2026, 1, 1, 12, tzinfo=UTC),
    }


async def _raw(conn: Any, rows: list[dict[str, Any]]) -> None:
    """Rows written as a build without the hint writer wrote them."""
    await conn.executemany(
        f"INSERT INTO loom.memory_refusals ({', '.join(COLUMNS)}) "
        f"VALUES ({', '.join(f'${n}' for n in range(1, len(COLUMNS) + 1))})",
        [tuple(r[c] for c in COLUMNS) for r in rows],
    )


async def _hints(conn: Any) -> list[dict[str, Any]]:
    rows = await conn.fetch(
        f"SELECT {', '.join(COLUMNS)} FROM loom.memory_refusals WHERE kind = 'unmarked' "
        "ORDER BY user_id, units, digest"
    )
    return [dict(r) for r in rows]


def _hint_of(literal: dict[str, Any]) -> dict[str, Any]:
    return {**literal, "kind": "unmarked"}


async def test_the_backfill_hints_each_unmarked_long_literal_once(conn: Any) -> None:
    unmarked = _row("literal", LONG, "a" * 64)
    marked = _row("literal", LONG, "b" * 64)
    short = _row("literal", domain.ANCHOR, "c" * 64)
    # The mark of another user's literal of the same digest marks only that one.
    other = _row("literal", LONG, "d" * 64, user="u2")
    await _raw(
        conn,
        [
            unmarked,
            marked,
            {**marked, "kind": "anchored"},
            short,
            other,
            {**other, "kind": "anchored", "user_id": "u3"},
        ],
    )
    sql = BACKFILL.read_text()
    await conn.execute(sql)
    expected = [_hint_of(unmarked), _hint_of(other)]
    assert await _hints(conn) == expected
    assert await conn.execute(sql) == "INSERT 0 0"
    assert await _hints(conn) == expected


async def test_the_writer_hints_a_long_literal_it_stores_without_its_mark(conn: Any) -> None:
    held_mark = _row("literal", LONG, "e" * 64)
    await _raw(conn, [{**held_mark, "kind": "anchored"}])
    unmarked = _row("literal", LONG, "f" * 64)
    marked = _row("literal", LONG, "1" * 64)
    async with conn.transaction():
        await refusals.insert_postgres(
            conn,
            [
                {**marked, "kind": "anchored"},
                {**marked, "kind": "anchor", "digest": "2" * 64},
                marked,
                unmarked,
                held_mark,
                _row("value", 0, "3" * 64),
            ],
        )
    assert await _hints(conn) == [_hint_of(unmarked)]
    # The same batch again stores nothing new.
    async with conn.transaction():
        await refusals.insert_postgres(conn, [unmarked])
    assert await _hints(conn) == [_hint_of(unmarked)]


async def test_the_export_leaves_out_hint_rows(
    conn: Any, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    literal = _row("literal", LONG, "4" * 64)
    async with conn.transaction():
        await refusals.insert_postgres(conn, [literal])
    assert await _hints(conn) == [_hint_of(literal)]

    @asynccontextmanager
    async def transaction() -> AsyncIterator[Any]:
        async with conn.transaction():
            yield conn

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "transaction", transaction)
    w = BundleWriter(tmp_path / "bundle")
    await _deletion_refusals(w, None, {"o": ["ns"]})
    with gzip.open(tmp_path / "bundle" / "memory_refusals.jsonl.gz", "rt") as fh:
        exported = [json.loads(line) for line in fh]
    assert [(r["kind"], r["digest"]) for r in exported] == [("literal", "4" * 64)]
