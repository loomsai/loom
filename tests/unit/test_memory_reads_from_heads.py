"""Under Postgres, the reads of a duplicate's canonical, a superseded row's successor, the
ids a scoped read may show, a 'high' row's entities and a copied key's sensitivity come from
the heads, through `pg_memory` readers that filter as the ClickHouse statements do (their
statements: test_pg_memory_reads.py; their answers on a real Postgres:
tests/integration/test_pg_memory_reads_from_heads.py); ClickHouse is sent nothing. Under
ClickHouse each still reads `loom.memory FINAL` and Postgres is sent nothing."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import pg
from server.identity.domain.read_scope import ReadFilters
from server.memory.app import edge_links
from server.memory.domain.search_types import RowKey
from server.memory.store import dedup, embeddings, pg_memory
from server.memory.store.dedup import SupersededSuccessor

OWN_SESSION = ReadFilters(scope="own_session", user_id="u", session_id="s")
CREATED = datetime(2026, 1, 2, 3, 4, 5)


def _mid(n: int) -> str:
    return f"00000000-0000-0000-0000-{n:012d}"


def _head(mid: str, key: str, **over: Any) -> dict[str, Any]:
    """A head as `pg_memory` returns it: stored sparse, decoded with every default."""
    row = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "u",
        "session_id": "s",
        "memory_key": key,
        "memory_id": mid,
        "memory_type": "semantic",
        "value": f"value of {key}",
        "version": 3,
        "source_class": "user",
        "content_sha256": "c" * 64,
        "created_at": CREATED,
        "updated_at": CREATED,
        "last_reinforced_at": CREATED,
        **over,
    }
    return pg_memory.decode_row(pg_memory.sparse_row(pg_memory.encode_row(row)))


class _NoClickHouse:
    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        raise AssertionError(f"a ClickHouse statement under Postgres: {sql}")


class _ClickHouse:
    def __init__(self) -> None:
        self.sql: list[str] = []

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.sql.append(sql)
        return []


_READERS = (
    "active_heads_by_ids",
    "keys_by_ids",
    "superseded_heads",
    "high_entities_by_ids",
    "head_sensitivities",
)


def _postgres(monkeypatch: pytest.MonkeyPatch, **answers: Any) -> list[tuple[Any, ...]]:
    """`pg_memory`'s readers answering `answers` by name, each call recorded."""
    calls: list[tuple[Any, ...]] = []

    def reader(name: str) -> Any:
        async def read(*args: Any, **kwargs: Any) -> Any:
            calls.append((name, *args, *sorted(kwargs.items())))
            return answers[name]

        return read

    monkeypatch.setattr(pg, "enabled", lambda: True)
    for name in _READERS:
        monkeypatch.setattr(pg_memory, name, reader(name))
    return calls


@pytest.mark.asyncio
async def test_canonicals_under_postgres_are_the_active_heads_read_in_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    heads = [
        _head(_mid(1), "k1", tags=["t"], valid_at=datetime(2025, 5, 6)),
        _head(_mid(5), "k5", namespace="n2", sensitivity="high"),
    ]
    calls = _postgres(monkeypatch, active_heads_by_ids=heads)
    ids = [_mid(5), _mid(1), "not-a-uuid"]
    rows = await dedup.canonical_rows_by_ids(
        "o", ["n2", "n", ""], ids, scope=OWN_SESSION, ch=_NoClickHouse()
    )
    assert [(r.namespace, r.canonical_id) for r in rows] == [("n", _mid(1)), ("n2", _mid(5))]
    one, five = rows
    assert (one.memory_key, one.value, one.tags, one.version) == ("k1", "value of k1", ("t",), 3)
    assert (one.agent, one.user_id, one.session_id) == ("a", "u", "s")
    assert (one.source_class, one.content_sha256) == ("user", "c" * 64)
    assert (one.created_at, one.valid_at) == ("2026-01-02 03:04:05", "2025-05-06 00:00:00")
    # No valid_at: '', which the substitute serves as it does ClickHouse's epoch.
    assert (five.sensitivity, five.valid_at) == ("high", "")
    wanted = [_mid(1), _mid(5)]
    assert calls == [("active_heads_by_ids", "o", ["n", "n2"], wanted, ("scope", OWN_SESSION))]


@pytest.mark.asyncio
async def test_live_ids_under_postgres_are_the_ids_keyed_in_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _postgres(monkeypatch, keys_by_ids={("n", _mid(1)): "k1", ("m", _mid(2)): "k2"})
    ids = [_mid(2), _mid(1), "junk"]
    got = await dedup.live_ids_in_scope("o", ["n", "m"], ids, scope=OWN_SESSION, ch=_NoClickHouse())
    assert got == {_mid(1), _mid(2)}
    assert calls == [("keys_by_ids", "o", ["m", "n"], [_mid(1), _mid(2)], ("scope", OWN_SESSION))]


@pytest.mark.asyncio
async def test_successors_under_postgres_name_the_successor_key_read_in_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old = [
        {**RowKey("n", "a", "u", "s", "old1")._asdict(), "superseded_by": _mid(11),
         "superseded_at": datetime(2026, 3, 1, 12)},
        {**RowKey("n", "a", "u", "s", "old2")._asdict(), "superseded_by": _mid(12),
         "superseded_at": datetime(2026, 2, 3, 4, 5, 6)},
        {**RowKey("m", "a", "u", "s", "old5")._asdict(), "superseded_by": "not-an-id",
         "superseded_at": datetime(2026, 2, 3, 4, 5, 6)},
    ]  # fmt: skip
    calls = _postgres(monkeypatch, superseded_heads=old, keys_by_ids={("n", _mid(11)): "new1"})
    pooled = [RowKey("n", "a", "u", "s", f"old{n}") for n in (1, 2)]
    pooled += [RowKey("m", "a", "u", "s", "old5"), RowKey("n", "a", "u", "s", "")]
    got = await dedup.superseded_successors("o", pooled, scope=OWN_SESSION, ch=_NoClickHouse())
    assert got == [
        SupersededSuccessor("n", "a", "u", "s", "old1", _mid(11), "new1", "2026-03-01 12:00:00"),
        # No live successor inside the scope: unnamed.
        SupersededSuccessor("n", "a", "u", "s", "old2", _mid(12), "", "2026-02-03 04:05:06"),
        SupersededSuccessor("m", "a", "u", "s", "old5", "not-an-id", "", "2026-02-03 04:05:06"),
    ]
    assert calls == [
        ("superseded_heads", "o", sorted(pooled[:3]), ("scope", OWN_SESSION)),
        ("keys_by_ids", "o", ["m", "n"], [_mid(11), _mid(12)], ("scope", OWN_SESSION)),
    ]


@pytest.mark.asyncio
async def test_rows_still_high_under_postgres_are_the_high_heads_entities(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _postgres(monkeypatch, high_entities_by_ids={_mid(1): ["Alice", "Bob"], _mid(3): []})
    write = SimpleNamespace(org="o", namespace="n")
    ids = [_mid(1), _mid(2), _mid(3)]
    high = await edge_links._rows_still_high(write, ids, ch=_NoClickHouse())
    assert high == {_mid(1): {"alice", "bob"}, _mid(3): set()}
    assert calls == [("high_entities_by_ids", "o", "n", ids)]


@pytest.mark.asyncio
async def test_head_sensitivities_under_postgres_read_the_heads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys = [("o", "n", "a", "u", "s", k) for k in ("k1", "k2")]
    calls = _postgres(monkeypatch, head_sensitivities={keys[0]: "high"})
    got = await embeddings.head_sensitivities(keys, ch=_NoClickHouse(), sequential=True)
    assert got == {keys[0]: "high"}
    assert calls == [("head_sensitivities", keys)]


@pytest.mark.asyncio
async def test_each_reader_under_clickhouse_reads_loom_memory_final(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def no_postgres(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("a Postgres read under ClickHouse")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    for name in _READERS:
        monkeypatch.setattr(pg_memory, name, no_postgres)
    ch = _ClickHouse()
    ids = [_mid(1)]
    await dedup.canonical_rows_by_ids("o", ["n"], ids, scope=OWN_SESSION, ch=ch)
    await dedup.live_ids_in_scope("o", ["n"], ids, scope=OWN_SESSION, ch=ch)
    await dedup.superseded_successors(
        "o", [RowKey("n", "a", "u", "s", "k")], scope=OWN_SESSION, ch=ch
    )
    await edge_links._rows_still_high(SimpleNamespace(org="o", namespace="n"), ids, ch=ch)
    await embeddings.head_sensitivities([("o", "n", "a", "u", "s", "k")], ch=ch, sequential=True)
    assert len(ch.sql) == 5
    assert all("FROM loom.memory FINAL" in sql for sql in ch.sql)
    # The two write-path reads keep their sequential consistency.
    assert all("select_sequential_consistency = 1" in sql for sql in ch.sql[3:])
