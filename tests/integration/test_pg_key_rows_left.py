"""Under the Postgres authority a speaker erasure's decision residue counts the rows its
purged keys still hold (`pg_memory.key_rows_left`), on a database of the test's own: a key's
head and its journal rows, and none of the same key under another org, namespace, agent, user
or session."""

from __future__ import annotations

from typing import Any

import pytest

from server.core import pg
from server.memory.store import pg_memory
from tests.integration._pg_database import own_database

pytestmark = pytest.mark.asyncio

# A distinct value per identity field, so a field read against another's placeholder finds
# nothing. The database is the test's own, so fixed names meet no other test's rows.
KEY = ("acme", "n", "a", "u", "s", "k")
# The same key with one identity field changed in each, so a count whose join drops that
# field counts the row too.
OTHERS = [
    ("other", "n", "a", "u", "s", "k"),
    ("acme", "m", "a", "u", "s", "k"),
    ("acme", "n", "b", "u", "s", "k"),
    ("acme", "n", "a", "v", "s", "k"),
    ("acme", "n", "a", "u", "t", "k"),
]


async def _rows(conn: Any, key: tuple[str, ...], seq: int, journal: int) -> None:
    """The key's head and `journal` journal rows from `seq` on."""
    org, namespace, agent, user_id, session_id, memory_key = key
    await conn.execute(
        "INSERT INTO loom.memory_current (org, namespace, agent, user_id, session_id, "
        "memory_key, memory_id, version, seq, content_sha256, row) "
        "VALUES ($1, $2, $3, $4, $5, $6, gen_random_uuid(), 1, $7, 'x', '{}')",
        *key,
        seq,
    )
    await conn.execute(
        f"INSERT INTO loom.memory_journal ({pg_memory.JOURNAL_COLUMNS}) "
        "SELECT $1, $2, s, now(), $3, $4, $5, $6, gen_random_uuid(), 1, 'x', 'a', 'derived', "
        """'', '{"row": {}, "audit": {}}' FROM generate_series($7::bigint, $8::bigint) s""",
        org,
        namespace,
        user_id,
        agent,
        session_id,
        memory_key,
        seq,
        seq + journal - 1,
    )


async def test_a_keys_rows_left_count_its_head_and_journal_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import asyncpg

    async with own_database() as dsn:
        conn = await asyncpg.connect(dsn)
        try:
            await _rows(conn, KEY, 1, journal=2)
            for seq, other in zip((11, 21, 31, 41, 51), OTHERS, strict=True):
                await _rows(conn, other, seq, journal=1)
            monkeypatch.setattr(pg, "fetchval", conn.fetchval)

            assert await pg_memory.key_rows_left([KEY]) == {
                "memory_current": 1,
                "memory_journal": 2,
            }
            assert await pg_memory.key_rows_left([KEY, *OTHERS]) == {
                "memory_current": 6,
                "memory_journal": 7,
            }
            assert await pg_memory.key_rows_left([(*KEY[:5], "missing")]) == {}
        finally:
            await conn.close()
