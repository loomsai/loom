"""The vector copy of a search document goes into `loom.memory_vectors` before the
document goes into `loom.memory_embeddings`, through a recording client.

A defect these fail on: a document written with no index row to a namespace whose build
names its model and width, a document written after its index insert failed, an index
insert that builds its graph inside the write, an index row for a tombstone, an unserved
status, an excluded type, a stub, another model or width, or a row the publication
refused, an index insert that spans more than 100 partitions, an index turned on by a
state nobody could read or by a method row with no build row, a state statement while
the index is turned off, an index row that does not carry its source row's `created_at`,
and an index insert that follows a state older than the wait for the publication's
locks.
"""

from __future__ import annotations

import re
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest

from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.memory.domain.vector_index import INDEX_COLUMNS, MEMORY_INDEX
from server.memory.store import inserts, refusals
from server.memory.store import vector_index as repo
from server.memory.store.shared import insert_shared_embedding
from server.settings import settings

ROOT = Path(__file__).resolve().parents[2]
MODEL, WIDTH = "fake-ngram-4", 4
S = index_state.sql(MEMORY_INDEX)
CREATED = datetime(2026, 1, 2, 3, 4, 5)


class _CH:
    """Records every statement in order, with its settings; answers the state read
    with `state` and fails the inserts into `failing`."""

    _client = object()  # connected, as the state cache checks

    def __init__(self, state: list[dict[str, Any]] | Exception, failing: str = "") -> None:
        self.state, self.failing = state, failing
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.blocks: dict[str, list[list[dict[str, Any]]]] = {}

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.calls.append(("read", sql, {}))
        if "FROM loom.memory_vector_state" in sql:
            if isinstance(self.state, Exception):
                raise self.state
            return self.state
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any] | None:
        self.calls.append(("read", sql, {}))
        return {"type_full": f"vector_similarity('hnsw', 'cosineDistance', {WIDTH}, 'i8')"}

    async def execute(self, sql: str, params: Any = None, *, settings: Any = None) -> None:
        self.calls.append(("execute", sql, dict(settings or {})))

    async def insert(self, table: str, rows: Any, settings: Any = None, **_: Any) -> None:
        self.calls.append(("insert", table, dict(settings or {})))
        if table == self.failing:
            raise RuntimeError("the insert failed")
        self.blocks.setdefault(table, []).append([dict(r) for r in rows])

    def inserts(self) -> list[str]:
        return [table for kind, table, _ in self.calls if kind == "insert"]

    def rows(self, table: str) -> list[dict[str, Any]]:
        return [r for block in self.blocks.get(table, []) for r in block]


def _state(namespace: str = "n", *, org_build: bool = True) -> list[dict[str, Any]]:
    rows = [{"namespace": namespace, "slot": vi.METHOD, "value": vi.HNSW, "detail": "{}"}]
    if org_build:
        detail = f'{{"model": "{MODEL}", "width": {WIDTH}, "reset": 1}}'
        rows.append({"namespace": namespace, "slot": vi.BUILD, "value": vi.READY, "detail": detail})
    return rows


def _row(key: str = "k", **over: Any) -> dict[str, Any]:
    row = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "u",
        "session_id": "s",
        "scope": "private",
        "memory_key": key,
        "memory_type": "semantic",
        "embedding_model": MODEL,
        "embedding_dim": WIDTH,
        "embedding": [0.5] * WIDTH,
        "version": 7,
        "created_at": CREATED,
        "status": "active",
        "tombstoned_at": None,
        "content_excerpt": "text",
    }
    return {**row, **over}


@pytest.fixture
def install(monkeypatch: pytest.MonkeyPatch):
    def _install(ch: _CH, *, off: bool = False) -> _CH:
        index_state.reset_cache()
        monkeypatch.setattr("server.core.ch.get_client", lambda: ch)
        monkeypatch.setattr(settings, "vector_index_memory_budget_bytes", 0 if off else None)

        @asynccontextmanager
        async def publication(_ch: Any, rows: Any, **_: Any):
            # The publication admits every row but those keyed `refused`.
            yield [r for r in rows if r["memory_key"] != "refused"]

        monkeypatch.setattr(refusals, "publication", publication)
        return ch

    yield _install
    index_state.reset_cache()


async def test_the_index_rows_go_in_before_the_documents(install: Any) -> None:
    """A namespace whose build names the model and width gets the index rows of the
    admitted rows first, in an insert that leaves the graph to a merge; each row is the
    document's identity, scope, model, key, version, created_at and vector."""
    ch = install(_CH(_state()))
    rows = [_row("k1"), _row("k2"), _row("refused")]
    await inserts.insert_embedding_rows(rows, ch=ch)  # type: ignore[arg-type]

    assert ch.inserts() == ["loom.memory_vectors", "loom.memory_embeddings"]
    settings_of = next(s for kind, t, s in ch.calls if t == "loom.memory_vectors")
    assert settings_of["materialize_skip_indexes_on_insert"] == 0
    assert settings_of["async_insert"] == 0
    assert ch.rows("loom.memory_vectors") == [
        {column: r[column] for column in INDEX_COLUMNS} for r in rows[:2]
    ]
    assert {r["created_at"] for r in ch.rows("loom.memory_vectors")} == {CREATED}


@pytest.mark.parametrize(
    "over",
    [
        {"tombstoned_at": CREATED},
        {"status": "superseded"},
        {"status": "proposed"},
        {"status": "duplicate"},
        {"memory_type": "reflection"},
        {"embedding_model": "other"},
        {"embedding_dim": 3, "embedding": [0.5] * 3},
        {"embedding_dim": 0},  # a stub
        {"namespace": "plain"},  # a namespace with no index
    ],
)
async def test_a_row_outside_the_row_predicate_gets_no_index_row(
    install: Any, over: dict[str, Any]
) -> None:
    ch = install(_CH(_state()))
    await inserts.insert_embedding_rows([_row(**over)], ch=ch)
    assert ch.inserts() == ["loom.memory_embeddings"]


async def test_index_rows_of_many_partitions_are_sent_in_blocks_of_100_first(
    install: Any,
) -> None:
    """51 orgs, both scopes: 102 index partitions, sent as two inserts before the
    documents."""
    ch = install(_CH(_state()))
    rows = [
        _row(f"k{i}", org=f"o{i}", scope=scope, agent="_shared" if scope == "shared" else "a")
        for i in range(51)
        for scope in ("private", "shared")
    ]
    await repo.write_index_rows(rows, await repo.read_targets(rows), ch=ch)
    blocks = ch.blocks["loom.memory_vectors"]
    assert [len({(r["org"], r["scope"]) for r in block}) for block in blocks] == [100, 2]
    assert sum(len(b) for b in blocks) == 102


async def test_each_orgs_state_is_read_before_the_publication_takes_its_locks(
    install: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    ch = install(_CH(_state()))
    entered: list[int] = []

    @asynccontextmanager
    async def publication(_ch: Any, rows: Any, **_: Any):
        entered.append(len(ch.calls))
        yield list(rows)

    monkeypatch.setattr(refusals, "publication", publication)
    await inserts.insert_embedding_rows([_row(f"k{i}", org=f"o{i}") for i in range(3)], ch=ch)
    state_reads = [i for i, (_, sql, _) in enumerate(ch.calls) if sql == S.state]
    assert len(state_reads) == 3 and max(state_reads) < entered[0]
    assert len(ch.rows("loom.memory_vectors")) == 3


@pytest.mark.parametrize(
    ("before", "after", "copies"),
    [
        (_state(), [{"namespace": "n", "slot": vi.METHOD, "value": vi.BRUTE_FORCE}], 0),
        ([], _state(), 1),
    ],
    ids=["turned-off", "turned-on"],
)
async def test_a_state_change_while_the_locks_are_awaited_reaches_the_index_insert(
    install: Any,
    monkeypatch: pytest.MonkeyPatch,
    before: list[dict[str, Any]],
    after: list[dict[str, Any]],
    copies: int,
) -> None:
    """The publication's wait outlives the cache entry the pre-read made and the
    namespace's method changes meanwhile: the index insert follows the new state."""
    ch = install(_CH(before))

    @asynccontextmanager
    async def publication(_ch: Any, rows: Any, **_: Any):
        index_state.reset_cache()  # the wait outlived the cache entry
        ch.state = after
        yield list(rows)

    monkeypatch.setattr(refusals, "publication", publication)
    await inserts.insert_embedding_rows([_row()], ch=ch)
    assert len(ch.rows("loom.memory_vectors")) == copies
    assert len(ch.rows("loom.memory_embeddings")) == 1


async def test_a_failed_index_insert_fails_the_write_before_any_document(install: Any) -> None:
    ch = install(_CH(_state(), failing="loom.memory_vectors"))
    with pytest.raises(RuntimeError, match="the insert failed"):
        await inserts.insert_embedding_rows([_row()], ch=ch)
    assert "loom.memory_embeddings" not in ch.inserts()


async def test_an_unreadable_state_or_no_build_row_writes_no_index_row(install: Any) -> None:
    ch = install(_CH(RuntimeError("down")))
    await inserts.insert_embedding_rows([_row()], ch=ch)
    assert ch.inserts() == ["loom.memory_embeddings"]

    ch = install(_CH(_state(org_build=False)))
    await inserts.insert_embedding_rows([_row()], ch=ch)
    assert ch.inserts() == ["loom.memory_embeddings"]


async def test_the_index_turned_off_sends_no_state_statement(install: Any) -> None:
    ch = install(_CH(_state()), off=True)
    await inserts.insert_embedding_rows([_row()], ch=ch)
    assert ch.inserts() == ["loom.memory_embeddings"]
    assert not any(S.state == sql for _, sql, _ in ch.calls)
    assert not any("memory_vector_state" in sql for _, sql, _ in ch.calls)


async def test_a_promoted_copy_gets_its_index_row_first(
    install: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(refusals, "assert_shared_publication", lambda *a, **k: None)
    ch = install(_CH(_state()))
    await insert_shared_embedding(_row(agent="_shared", scope="shared", user_id="-"), ch=ch)
    assert ch.inserts() == ["loom.memory_vectors", "loom.memory_embeddings"]
    (copy,) = ch.rows("loom.memory_vectors")
    assert (copy["agent"], copy["scope"], copy["created_at"]) == ("_shared", "shared", CREATED)


def test_the_memory_index_migration_is_the_file_that_creates_its_table() -> None:
    (path,) = (ROOT / "schemas/migrations").glob(f"{MEMORY_INDEX.migration:03d}_*.sql")
    text = path.read_text()
    assert re.search(r"CREATE TABLE IF NOT EXISTS loom\.memory_vectors\b", text)
    assert re.search(r"CREATE TABLE IF NOT EXISTS loom\.memory_vector_state\b", text)
