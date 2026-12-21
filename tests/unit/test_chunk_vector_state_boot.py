"""The one-time step `state_copied:chunk_vector_state`, which copies the document vector
index state a ClickHouse-only deployment left: under the Postgres authority, once, before
the process serves, a page at a time under the step's lock, resumable from the last key a
page committed; under the ClickHouse authority, nothing
(server/knowledge/app/vector_state_boot.py, server/core/mode_steps.py).

A defect these fail on: a row copied twice, left out, or copied with another version
than ClickHouse's millisecond or another vector class; a page read or inserted by more
than one booting process; a walk cut short that starts over or skips rows; a row whose
name, detail, value or actor Postgres cannot store failing every boot; a cursor Postgres
cannot store, or one that stays behind a page of rows left out; a page read without
sequential reads; a row of an unfinished erasure's scope left out; and the step missing
from the boot's steps.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest

from server import boot
from server.core import mode_steps, pg
from server.core.ch import sequential_reads_active
from server.core.vectors.index import domain as vi
from server.core.vectors.index import pg_state
from server.core.vectors.index import state as index_state
from server.erasure.domain.scopes import Unfinished, unfinished
from server.knowledge.app import vector_state_boot
from server.knowledge.domain.chunk_terms import TERMS
from server.knowledge.domain.vector_index import DOCUMENT_INDEX
from server.knowledge.store import vector_state_copy
from tests.unit import clickhouse_local
from tests.unit.lifespan_calls import lifespan_calls
from tests.unit.pg_state_fake import FakePg, Session

Key = tuple[str, str, str]
START: Key = ("", "", "")
BASE_MS = 1_765_000_000_123
STEP = vector_state_boot.STEP


def row(org: str, ns: str, slot: str, value: str = "", detail: Any = None, **kw: Any) -> dict:
    """A row of the ClickHouse table as the page read answers it."""
    return {
        "org": org,
        "namespace": ns,
        "slot": slot,
        "value": value,
        "detail": detail if isinstance(detail, str) else json.dumps(detail or {}),
        "actor": kw.get("actor", "process:x"),
        "written_ms": kw.get("written_ms", BASE_MS),
        "vector_class": kw.get("vector_class", "documents"),
    }


def key(r: dict[str, Any]) -> Key:
    return (r["org"], r["namespace"], r["slot"])


class PagedCH:
    """The ClickHouse table, answering the copy's page read alone, as its statement
    does: the rows after the key in key order, at most `n`. `fail` is the read numbers
    (from 0) that raise; `sequential` records whether each read ran under sequential
    reads."""

    def __init__(self, rows: list[dict[str, Any]], *, fail: tuple[int, ...] = ()) -> None:
        self.rows = sorted(rows, key=key)
        self.pages: list[Key] = []
        self.sequential: list[bool] = []
        self.fail = fail

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert sql == vector_state_copy.PAGE
        after = (params["org"], params["ns"], params["slot"])
        read = len(self.pages)
        self.pages.append(after)
        self.sequential.append(sequential_reads_active())
        await asyncio.sleep(0)
        if read in self.fail:
            raise ConnectionError("the replica went away")
        return [dict(r) for r in self.rows if key(r) > after][: params["n"]]


@pytest.fixture
def db(monkeypatch: pytest.MonkeyPatch) -> FakePg:
    monkeypatch.setattr(vector_state_boot, "PAGE_ROWS", 2)
    return FakePg().install(monkeypatch)


@pytest.fixture
def sessions(db: FakePg, monkeypatch: pytest.MonkeyPatch) -> list[Session]:
    """Every boot session opened, in order; each one closes with its boot."""
    made: list[Session] = []

    @asynccontextmanager
    async def migration_session() -> AsyncIterator[Session]:
        session = Session(db)
        made.append(session)
        try:
            yield session
        finally:
            session.close()

    monkeypatch.setattr(pg, "migration_session", migration_session)
    return made


async def copy(ch: PagedCH, left_out: Unfinished | None = None) -> int:
    """One booting process's run of the step."""
    step = vector_state_boot.mode_step(ch, left_out or Unfinished())
    return await mode_steps.run_once(STEP, step)


def _sent(sessions: list[Session], sql: str) -> int:
    return sum(s.sent.count(sql) for s in sessions)


def _cursor(db: FakePg) -> Key:
    """The step's recorded cursor, as the next walk reads it."""
    org, namespace, slot = pg.restore_text(db.steps[STEP]["cursor"])
    return (org, namespace, slot)


def _passed(db: FakePg) -> bool:
    record = db.steps.get(STEP)
    return record is not None and record["passed_at"] is not None and record["cursor"] is None


# In key order.
FIVE = [
    row("a", "n1", vi.BUILD, vi.READY, {"reset": BASE_MS + 1, "rows": 9}, written_ms=BASE_MS + 2),
    row("a", "n1", vi.METHOD, vi.HNSW, written_ms=BASE_MS),
    row("a", "n1", vi.RESET, "", {"reason": "set"}, written_ms=BASE_MS + 1),
    row("a", "n2", TERMS, "complete", {"cursor": ["doc://x", 3]}, written_ms=BASE_MS + 3),
    row("b", "n1", "terms_reset", "", written_ms=BASE_MS + 4),
]


@pytest.mark.parametrize(
    ("rows", "pages"),
    [
        # A short last page ends the walk.
        (FIVE, [START, key(FIVE[1]), key(FIVE[3])]),
        # A full last page is followed by an empty one, which ends it.
        (FIVE[:4], [START, key(FIVE[1]), key(FIVE[3])]),
    ],
)
async def test_every_row_is_copied_once_with_its_millisecond(
    db: FakePg, sessions: list[Session], rows: list[dict[str, Any]], pages: list[Key]
) -> None:
    ch = PagedCH(rows)
    assert await copy(ch) == len(rows)
    assert ch.pages == pages
    assert db.rows == {
        key(r): {
            "value": r["value"],
            "detail": json.loads(r["detail"]),
            "actor": r["actor"],
            "written_ms": r["written_ms"],
            "vector_class": r["vector_class"],
        }
        for r in rows
    }
    assert _passed(db)
    assert _sent(sessions, pg_state.COPY_ROWS) == (len(rows) + 1) // 2
    assert not db.step_lock.locked()
    # The copied build row still names its reset: the build does not begin again.
    state = await index_state.build_state(DOCUMENT_INDEX, "a", "n1")
    assert state.reset == BASE_MS + 1 == state.detail["reset"]


async def test_every_page_is_read_with_sequential_reads(
    db: FakePg, sessions: list[Session]
) -> None:
    ch = PagedCH(FIVE)
    await copy(ch)
    assert ch.sequential == [True, True, True]


async def test_a_boot_after_the_step_passed_reads_its_record_alone(
    db: FakePg, sessions: list[Session]
) -> None:
    ch = PagedCH(FIVE)
    await copy(ch)
    ch.pages.clear()
    assert await copy(ch) == 0
    assert sessions[-1].sent == [mode_steps._LOCK, mode_steps._READ]
    assert ch.pages == []


async def test_a_walk_cut_short_goes_on_after_its_last_committed_page(
    db: FakePg, sessions: list[Session]
) -> None:
    ch = PagedCH(FIVE, fail=(1,))
    with pytest.raises(ConnectionError):
        await copy(ch)
    assert set(db.rows) == {key(FIVE[0]), key(FIVE[1])}
    assert _cursor(db) == key(FIVE[1])
    assert db.steps[STEP]["passed_at"] is None
    assert not db.step_lock.locked()
    assert await copy(ch) == 3
    assert ch.pages == [START, key(FIVE[1]), key(FIVE[1]), key(FIVE[3])]
    assert set(db.rows) == {key(r) for r in FIVE}
    assert _passed(db)


async def test_booters_together_read_and_insert_each_page_once(
    db: FakePg, sessions: list[Session]
) -> None:
    """Eight processes boot at once: one walks, each page is read and inserted once,
    and none returns before the step passed."""
    ch = PagedCH(FIVE)

    async def boot_one() -> int:
        copied = await copy(ch)
        assert _passed(db)
        return copied

    copied = await asyncio.gather(*(boot_one() for _ in range(8)))
    assert sorted(copied) == [0] * 7 + [5]
    assert ch.pages == [START, key(FIVE[1]), key(FIVE[3])]
    assert _sent(sessions, pg_state.COPY_ROWS) == 3
    assert _sent(sessions, mode_steps._PASS) == 1
    assert len(db.rows) == 5


async def test_a_dead_walker_s_successor_goes_on_from_the_cursor(
    db: FakePg, sessions: list[Session]
) -> None:
    """The walker's second read fails and its session ends, which frees the lock; a
    process that waited takes it and walks on from the last committed page."""
    ch = PagedCH(FIVE, fail=(1,))
    first, second = await asyncio.gather(copy(ch), copy(ch), return_exceptions=True)
    assert isinstance(first, ConnectionError) or isinstance(second, ConnectionError)
    assert 3 in (first, second)
    assert ch.pages == [START, key(FIVE[1]), key(FIVE[1]), key(FIVE[3])]
    assert {key(r) for r in FIVE} == set(db.rows)
    assert _passed(db)


async def test_an_empty_table_passes_the_step(db: FakePg, sessions: list[Session]) -> None:
    ch = PagedCH([])
    assert await copy(ch) == 0
    assert ch.pages == [START]
    assert _passed(db)
    assert _sent(sessions, pg_state.COPY_ROWS) == 0
    assert _sent(sessions, mode_steps._ADVANCE) == 0


# A row whose names Postgres cannot store, between storable ones: the first page ends on
# one, the second holds two alone.
SKIPPED = [
    row("a", "n1", vi.METHOD, vi.HNSW),
    row("a", "n2\x00", vi.METHOD, vi.HNSW),
    row("a", "n3", "s\x00", ""),
    row("a\x00", "n4", vi.RESET, ""),
    row("b", "n5", vi.METHOD, vi.BRUTE_FORCE),
]


async def test_a_row_postgres_cannot_name_is_left_out_and_the_walk_goes_past_it(
    db: FakePg, sessions: list[Session]
) -> None:
    """Each page is read after the last key read, left out or not: a page of rows left
    out still moves the cursor, which holds their names as Postgres can store them."""
    ch = PagedCH(SKIPPED)
    assert await copy(ch) == 2
    rows = sorted(SKIPPED, key=key)
    assert ch.pages == [START, key(rows[1]), key(rows[3])]
    assert set(db.rows) == {("a", "n1", vi.METHOD), ("b", "n5", vi.METHOD)}
    assert _sent(sessions, mode_steps._ADVANCE) == 2
    assert _passed(db)


async def test_a_walk_cut_after_a_page_of_rows_left_out_goes_on_after_them(
    db: FakePg, sessions: list[Session]
) -> None:
    rows = sorted(SKIPPED, key=key)
    ch = PagedCH(SKIPPED, fail=(2,))
    with pytest.raises(ConnectionError):
        await copy(ch)
    assert _cursor(db) == key(rows[3])
    assert await copy(ch) == 1
    assert ch.pages == [START, key(rows[1]), key(rows[3]), key(rows[3])]
    assert set(db.rows) == {("a", "n1", vi.METHOD), ("b", "n5", vi.METHOD)}


async def test_an_unfinished_erasure_s_rows_are_copied(db: FakePg, sessions: list[Session]) -> None:
    """The state is keyed by namespace, and a user erasure's pending reset is how its
    resumed drop finds the namespaces it was dropping: no scope is left out."""
    pending = {"reason": vi.RESET_ERASURE, "drop": vi.DROP_PENDING}
    left_out = unfinished(
        [
            {"org": "a", "scope_type": "user_id", "scope_value": "erased"},
            {"org": "a", "scope_type": "namespace", "scope_value": "n1"},
            {"org": "b", "scope_type": "something new", "scope_value": "x"},
        ]
    )
    ch = PagedCH([row("a", "n1", vi.RESET, "", pending), row("b", "n", vi.METHOD, vi.HNSW)])
    assert await copy(ch, left_out) == 2
    assert await index_state.pending_drops(DOCUMENT_INDEX, "a") == ["n1"]


async def test_a_detail_postgres_cannot_store_is_copied_exactly(
    db: FakePg, sessions: list[Session]
) -> None:
    """A build cursor and sample and a postings cursor that copy a chunk key holding a
    NUL or a lone surrogate (as JSON escapes in ClickHouse's text) read back exactly."""
    build = {"cursor": ["doc\x00one", 3], "sample": [["doc\udc80two", 1, 2]], "rows": 4}
    terms = {"cursor": ["doc\x00one", 7]}
    ch = PagedCH(
        [
            row("a", "n", vi.METHOD, vi.HNSW),
            row("a", "n", vi.BUILD, vi.BUILDING, json.dumps(build)),
            row("a", "n", TERMS, "filling", json.dumps(terms)),
        ]
    )
    assert await copy(ch) == 3
    state = await index_state.build_state(DOCUMENT_INDEX, "a", "n")
    assert state.detail == build
    held, _now_ms = await pg_state.read_slots((TERMS,), org="a", namespace="n")
    assert [r["detail"] for r in held] == [terms]


@pytest.mark.parametrize(
    "detail", ["[1, 2]", '"text"', "not json", "", '{"a\\u0000b": 1}', '{"k": {"\\udc80": 1}}']
)
async def test_a_detail_that_is_no_object_or_has_a_bad_key_is_copied_as_empty(
    db: FakePg, sessions: list[Session], detail: str
) -> None:
    ch = PagedCH([row("a", "n", vi.BUILD, vi.READY, detail)])
    assert await copy(ch) == 1
    assert db.rows[("a", "n", vi.BUILD)]["detail"] == {}


async def test_a_value_or_actor_postgres_cannot_store_is_copied_as_empty(
    db: FakePg, sessions: list[Session]
) -> None:
    ch = PagedCH(
        [
            row("a", "n", vi.METHOD, "hn\x00sw"),
            row("a", "n", vi.BUILD, vi.READY, actor="process:\udc80"),
        ]
    )
    assert await copy(ch) == 2
    assert db.rows[("a", "n", vi.METHOD)]["value"] == ""
    assert db.rows[("a", "n", vi.BUILD)]["actor"] == ""
    assert db.rows[("a", "n", vi.BUILD)]["value"] == vi.READY


async def test_a_row_keeps_its_vector_class_and_one_with_none_is_a_documents_row(
    db: FakePg, sessions: list[Session]
) -> None:
    """A slot of another class keeps the class its row names; an empty class, or one
    Postgres cannot store, reads as the documents class, as the column's default does."""
    ch = PagedCH(
        [
            row("a", "n", "method/code/repo@main", "ivf", vector_class="code"),
            row("a", "n", vi.METHOD, vi.HNSW, vector_class=""),
            row("a", "n", vi.RESET, "", vector_class="co\x00de"),
        ]
    )
    assert await copy(ch) == 3
    assert db.rows[("a", "n", "method/code/repo@main")]["vector_class"] == "code"
    assert db.rows[("a", "n", vi.METHOD)]["vector_class"] == "documents"
    assert db.rows[("a", "n", vi.RESET)]["vector_class"] == "documents"


async def test_clickhouse_only_copies_nothing_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.settings import settings

    def refused(*_: Any, **__: Any) -> Any:
        raise AssertionError("a Postgres call under the ClickHouse authority")

    monkeypatch.setattr(settings, "storage_authority", "clickhouse")
    monkeypatch.setattr(pg, "migration_session", refused)
    monkeypatch.setattr(pg, "fetch", refused)
    ch = PagedCH(FIVE)
    await boot.carry_moved_queues(ch)
    assert ch.pages == []


async def test_the_step_runs_before_the_process_registers_or_starts_its_workers() -> None:
    """The orphan sweep of a worker this process leads drops the partitions of a
    namespace whose method row is not copied yet."""
    calls = lifespan_calls()
    carry = calls.index("boot.carry_clickhouse_only_rows")
    assert carry < calls.index("register_process")
    assert carry < calls.index("_workers_child.worker_runner")
    # The boot's step reads the client it is given; a short page is the last.
    ch = PagedCH(FIVE)
    read = await boot.MODE_STEPS[STEP](ch, Unfinished()).page(None)
    assert ch.pages == [START] and read.last is None


def _ms(at: str) -> int:
    return int(datetime.fromisoformat(at).replace(tzinfo=UTC).timestamp() * 1000)


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="needs the clickhouse binary")
async def test_the_page_read_runs_on_the_table(tmp_path: Path) -> None:
    """The page statement on the production table: the newest version of each slot,
    in the bytes' key order after the key (a NUL first), its version to the
    millisecond, at most `n`."""
    kept = clickhouse_local.KeptCH(tmp_path, clickhouse_local.ddl("chunk_vector_state"))
    stored = [
        ("a", "n1", vi.METHOD, vi.BRUTE_FORCE, "{}", "2026-01-01 00:00:00.001"),
        ("a", "n1", vi.METHOD, vi.HNSW, "{}", "2026-01-01 00:00:00.123"),
        ("a", "n1", vi.BUILD, vi.READY, '{"cursor": ["doc\\u0000x", 1]}', "2026-01-01 00:00:01.5"),
        ("a", "n\x002", vi.RESET, "", '{"reason": "set"}', "2026-01-01 00:00:02.000"),
        ("b", "n", TERMS, "complete", "{}", "2026-01-01 00:00:03.999"),
    ]
    columns = ("org", "namespace", "slot", "value", "detail", "written_at")
    await kept.insert(
        "loom.chunk_vector_state",
        [dict(zip(columns, r, strict=True)) | {"actor": "t"} for r in stored],
    )
    # A row of another class, as a writer that names the class inserts it.
    await kept.insert(
        "loom.chunk_vector_state",
        [
            {
                "org": "c",
                "namespace": "n",
                "slot": "method/code/repo@main",
                "value": "ivf",
                "written_at": "2026-01-01 00:00:04.000",
                "vector_class": "code",
            }
        ],
    )

    async def page(after: Key, n: int) -> list[dict[str, Any]]:
        return await vector_state_copy.page(after, n, ch=kept)

    first = await page(START, 2)
    assert [(*key(r), r["value"], int(r["written_ms"])) for r in first] == [
        ("a", "n\x002", vi.RESET, "", _ms("2026-01-01 00:00:02.000")),
        ("a", "n1", vi.BUILD, vi.READY, _ms("2026-01-01 00:00:01.500")),
    ]
    assert json.loads(first[1]["detail"]) == {"cursor": ["doc\x00x", 1]}
    rest = await page(key(first[-1]), 2)
    assert [(*key(r), r["value"], int(r["written_ms"])) for r in rest] == [
        ("a", "n1", vi.METHOD, vi.HNSW, _ms("2026-01-01 00:00:00.123")),
        ("b", "n", TERMS, "complete", _ms("2026-01-01 00:00:03.999")),
    ]
    # A row inserted without the class is the documents class's.
    assert {r["vector_class"] for r in first + rest} == {"documents"}
    last = await page(key(rest[-1]), 2)
    assert [(*key(r), r["vector_class"]) for r in last] == [
        ("c", "n", "method/code/repo@main", "code")
    ]
    assert await page(key(last[-1]), 2) == []
