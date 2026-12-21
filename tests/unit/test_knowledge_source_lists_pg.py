"""The document sources' retirement queue and exclusion lists under the Postgres authority
(`server/knowledge/store/pg_source_retirements.py`, `pg_source_exclusions.py`): every read
and write of theirs is a Postgres statement and none reaches ClickHouse; a removal writes
its entry and the source's inactive row in one transaction; the worker's walk keeps the
ClickHouse walk's order and cursor; the first boot copies the pending entries and the
lists once; and the namespace erasure deletes both in its registry step. The ClickHouse
authority's statements are pinned in tests/unit/test_knowledge_source_lists_ch_path.py,
and the statements run on Postgres in tests/integration/test_knowledge_source_lists_pg.py."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import authority_copy, mode_steps, pg
from server.core.errors import ValidationError
from server.erasure.store import mutations, org_scope, steps_pg
from server.knowledge.app import mirrors as app_mirrors
from server.knowledge.app import sources as source_ops
from server.knowledge.app import sources_boot
from server.knowledge.domain.source_exclusions import STATE_KEY_PREFIX as EXCLUSIONS_PREFIX
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import (
    pg_source_exclusions,
    pg_source_retirements,
    pg_sources,
    source_retirements,
    sources,
)
from server.knowledge.store import source_state_copies as state_copies
from server.knowledge.store.source_exclusions import StoredList
from tests.unit import test_knowledge_source_lists_ch_path as ch_path
from tests.unit import test_knowledge_sources_ch_path as registry_path
from tests.unit.ch_fake import RecordingCH

ORG, NS, MIRROR = ch_path.ORG, ch_path.NS, ch_path.MIRROR
ENTRY = ch_path.ENTRY
PREFIX = source_retirements.PREFIX
TABLES = ("loom.knowledge_source_retirements", "loom.knowledge_source_exclusions")


class FakePG:
    """Postgres's statement functions, each statement recorded as (where, sql, args),
    `where` being `pool` or `tx` (a transaction's connection), and answered by the first
    route whose text it contains."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, tuple[Any, ...]]] = []
        self.routes: list[tuple[str, Any]] = []

    def on(self, fragment: str, answer: Any) -> FakePG:
        self.routes.append((fragment, answer))
        return self

    def answer(self, where: str, sql: str, args: tuple[Any, ...], default: Any) -> Any:
        self.calls.append((where, sql, args))
        for fragment, answer in self.routes:
            if fragment in sql:
                if isinstance(answer, Exception):
                    raise answer
                return answer
        return default

    def sql(self) -> list[str]:
        return [sql for _, sql, _ in self.calls]


@pytest.fixture
def fake_pg(monkeypatch: pytest.MonkeyPatch) -> FakePG:
    fake = FakePG()
    monkeypatch.setattr(pg, "enabled", lambda: True)
    for name, default in (("fetch", []), ("fetchrow", None), ("fetchval", None)):

        def make(default: Any = default) -> Any:
            async def call(sql: str, *args: Any) -> Any:
                return fake.answer("pool", sql, args, default)

            return call

        monkeypatch.setattr(pg, name, make())

    async def execute(sql: str, *args: Any) -> Any:
        return fake.answer("pool", sql, args, "INSERT 0 1")

    monkeypatch.setattr(pg, "execute", execute)

    class _Conn:
        async def fetch(self, sql: str, *args: Any) -> Any:
            return fake.answer("tx", sql, args, [])

        async def fetchval(self, sql: str, *args: Any) -> Any:
            return fake.answer("tx", sql, args, 1)

        async def execute(self, sql: str, *args: Any) -> Any:
            return fake.answer("tx", sql, args, "DELETE 0")

        def transaction(self) -> Any:
            return contextlib.nullcontext()

    @contextlib.asynccontextmanager
    async def session(*_: Any, **__: Any) -> AsyncIterator[_Conn]:
        yield _Conn()

    monkeypatch.setattr(pg, "transaction", session)
    monkeypatch.setattr(pg, "dedicated", session)
    monkeypatch.setattr(sources, "naive_utc_now_seconds", lambda: registry_path.AT)
    return fake


@pytest.fixture
def clickhouse(monkeypatch: pytest.MonkeyPatch) -> RecordingCH:
    """The ClickHouse client the stores reach when the caller passes none."""
    ch = RecordingCH(strict=False)
    for module in (source_retirements, sources):
        monkeypatch.setattr(module, "_default_client", lambda: ch)
    return ch


def test_every_queue_and_list_call_is_a_postgres_statement(fake_pg: FakePG) -> None:
    """Each call the ClickHouse path pins sends Postgres a statement and ClickHouse none:
    Postgres mode writes no `knowledge_source_retire:` or `knowledge_source_exclusions:`
    key to ClickHouse and reads none there."""
    for label, call in ch_path.CALLS.items():
        ch = RecordingCH(strict=True)
        before = len(fake_pg.calls)
        asyncio.run(call(ch))
        assert ch.calls == [], label
        assert len(fake_pg.calls) > before or label == "exclusions_read_none", label
    assert all(any(t in sql for t in TABLES) for sql in fake_pg.sql())


def test_a_finished_retirement_deletes_its_row_and_pending_reads_its_existence(
    fake_pg: FakePG,
) -> None:
    asyncio.run(source_retirements.write(ENTRY, pending=False))
    ((_, sql, args),) = fake_pg.calls
    assert sql.startswith("DELETE FROM loom.knowledge_source_retirements")
    assert args == (ORG, MIRROR, ENTRY.source_id)

    assert asyncio.run(source_retirements.pending(ENTRY)) is False
    fake_pg.on("SELECT 1 FROM loom.knowledge_source_retirements", 1)
    assert asyncio.run(source_retirements.pending(ENTRY)) is True


def test_a_queued_entry_is_upserted_with_its_typed_fields(fake_pg: FakePG) -> None:
    asyncio.run(source_retirements.write(ENTRY, pending=True))
    ((_, sql, args),) = fake_pg.calls
    assert "ON CONFLICT (org, namespace, source_id) DO UPDATE" in sql
    assert args == (
        ORG,
        MIRROR,
        ENTRY.source_id,
        NS,
        "docs",
        "gdrive",
        source_retirements.REMOVED,
        datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
        pg_sources.org_cursor(ORG),
    )


@pytest.mark.parametrize(
    "after,bound",
    [
        (("", ""), ("", "")),
        ((PREFIX + ENTRY.source_id, "AB"), (ENTRY.source_id, "AB")),
        # Before every key of the queue, as ClickHouse orders them: from the start.
        (("a", "AB"), ("", "")),
    ],
)
def test_the_walk_keeps_the_clickhouse_walk_s_position_and_rows(
    fake_pg: FakePG, after: tuple[str, str], bound: tuple[str, str]
) -> None:
    stored = {
        "org": ORG,
        "namespace": MIRROR,
        "source_id": ENTRY.source_id,
        "source_namespace": NS,
        "name": "docs",
        "kind": "gdrive",
        "reason": "removed",
        "queued_at": datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC),
        "org_cursor": pg_sources.org_cursor(ORG),
        "state_key": PREFIX + ENTRY.source_id,
    }
    fake_pg.on("FROM loom.knowledge_source_retirements", [stored])

    (row,) = asyncio.run(source_retirements.page(after))

    ((_, sql, args),) = fake_pg.calls
    assert "WHERE (source_id, org_cursor) > ($2, $3) ORDER BY source_id, org_cursor" in sql
    assert args == (PREFIX, *bound, source_retirements.PAGE_SIZE)
    # The worker reads either store's row the same way, and its cursor names no org.
    assert source_retirements.from_row(row) == ENTRY
    assert (row["state_key"], row["org_cursor"]) == (ENTRY.key, pg_sources.org_cursor(ORG))
    assert ORG not in json.dumps([row["state_key"], row["org_cursor"]])


def test_a_walk_past_every_key_of_the_queue_reads_nothing(fake_pg: FakePG) -> None:
    assert asyncio.run(source_retirements.page(("z", ""))) == []
    assert fake_pg.calls == []


def test_text_postgres_cannot_store_is_refused_before_any_statement(fake_pg: FakePG) -> None:
    bad = source_retirements.Retirement(
        ORG, NS, "a\x00b", ENTRY.source_id, "gdrive", MIRROR, queued_at=ENTRY.queued_at
    )
    with pytest.raises(ValidationError, match="name holds a NUL"):
        asyncio.run(pg_source_retirements.put(bad))
    with pytest.raises(ValidationError, match="name holds a NUL"):
        asyncio.run(ch_path.write_list(ORG, NS, "a\x00b", source_id="", detail=""))
    # A read that binds such text answers as for no row.
    assert asyncio.run(ch_path.read_lists(ORG, NS, ["a\x00b"])) == {}
    nul_home = source_retirements.Retirement(ORG, NS, "docs", ENTRY.source_id, "gdrive", "a\x00b")
    assert asyncio.run(pg_source_retirements.pending(nul_home)) is False
    assert fake_pg.calls == []


def test_the_lists_read_and_write_whole_rows(fake_pg: FakePG) -> None:
    fake_pg.on("SELECT name", [{"name": "docs", "source_id": ENTRY.source_id, "detail": "[]"}])
    got = asyncio.run(ch_path.read_lists(ORG, NS, ["docs", "wiki"]))
    assert got == {"docs": StoredList(ENTRY.source_id, "[]")}
    asyncio.run(ch_path.write_list(ORG, NS, "docs", source_id="", detail=""))
    (_, read_sql, read_args), (_, write_sql, write_args) = fake_pg.calls
    assert "name = ANY($3::text[])" in read_sql and read_args == (ORG, NS, ["docs", "wiki"])
    assert "ON CONFLICT (org, namespace, name) DO UPDATE" in write_sql
    assert write_args == (ORG, NS, "docs", "", "")


def _source() -> KnowledgeSource:
    return dataclasses.replace(registry_path.SOURCE, access=MIRRORED_ACCESS)


def test_a_removal_writes_its_entry_and_the_inactive_row_in_one_transaction(
    fake_pg: FakePG, clickhouse: RecordingCH, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def mirror(org: str, namespace: str) -> str:
        return MIRROR

    monkeypatch.setattr(app_mirrors, "live_mirror", mirror)
    src = _source()

    queued = asyncio.run(source_ops._queue_removal(src))
    assert queued is not None and queued.home == MIRROR
    assert fake_pg.calls == []  # left to the row's transaction

    retired = source_ops.domain.retired(src, True)
    asyncio.run(source_ops._write_removed(retired, queued))
    where = [(w, sql.strip().split(" (")[0]) for w, sql, _ in fake_pg.calls]
    assert where == [
        ("tx", "INSERT INTO loom.knowledge_source_retirements"),
        ("tx", "INSERT INTO loom.knowledge_sources AS s"),
    ]
    assert clickhouse.calls == []


def test_a_fault_between_the_entry_and_the_row_rolls_back_both(
    fake_pg: FakePG, clickhouse: RecordingCH
) -> None:
    """The row's upsert answers SOURCE_EXISTS when another source took the name: the
    transaction the entry went in raises, so neither commits."""
    fake_pg.on("INSERT INTO loom.knowledge_sources", None)
    with pytest.raises(ValidationError, match="exists"):
        asyncio.run(sources.insert_retired(source_ops.domain.retired(_source(), True), ENTRY))
    assert [w for w, _, _ in fake_pg.calls] == ["tx", "tx"]


def test_on_clickhouse_a_removal_writes_its_entry_before_the_row_as_before(
    monkeypatch: pytest.MonkeyPatch, clickhouse: RecordingCH
) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(sources, "naive_utc_now_seconds", lambda: registry_path.AT)

    async def mirror(org: str, namespace: str) -> str:
        return MIRROR

    monkeypatch.setattr(app_mirrors, "live_mirror", mirror)
    src = _source()

    queued = asyncio.run(source_ops._queue_removal(src))
    asyncio.run(source_ops._write_removed(source_ops.domain.retired(src, True), queued))

    assert [(s.kind, s.table) for s in clickhouse.calls] == [
        ("insert", "loom.code_index_state"),
        ("insert", "loom.knowledge_sources"),
    ]
    assert clickhouse.calls[0].rows[0]["state_key"] == PREFIX + src.source_id


def _run(step: mode_steps.Step) -> list[Any]:
    async def go() -> list[Any]:
        inserted: list[Any] = []
        after: Any = None
        while True:
            page = await step.page(after)
            if page.insert is not None:
                inserted.append(await page.insert(object()))
            if page.last is None:
                return inserted
            after = page.last

    return asyncio.run(go())


def _state_row(state_key: str, value: str, detail: str, **changes: Any) -> dict[str, Any]:
    row = {
        "org": ORG,
        "namespace": MIRROR,
        "state_key": state_key,
        "state_value": value,
        "detail": detail,
        "updated_at": datetime(2026, 1, 2, 3, 4, 5),
    }
    return {**row, **changes}


async def _no_deletions() -> frozenset[str]:
    return frozenset()


def test_the_retirement_copy_takes_the_pending_entries_that_parse(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    ch = RecordingCH(strict=False)
    asyncio.run(source_retirements.write(ENTRY, pending=True, ch=ch))
    detail = ch.calls[0].rows[0]["detail"]
    other = "00000000-0000-4000-8000-000000000002"
    rows = [
        _state_row(ENTRY.key, "pending", detail),
        _state_row(PREFIX + other, "", ""),  # finished
        _state_row(PREFIX + "not-an-id", "pending", detail),  # does not parse
        _state_row(ENTRY.key, "pending", detail, org="a\x00b"),
    ]
    keys = [state_copies.StateKey(r["org"], r["namespace"], r["state_key"], 1) for r in rows]
    walked: list[Any] = []

    async def page_keys(after: Any, *, prefix: str, ch: Any) -> list[Any]:
        assert prefix == PREFIX
        walked.append(after)
        return keys if after == ("", "", "") else []

    async def page_rows(first: Any, last: Any, *, prefix: str, ch: Any) -> list[Any]:
        assert prefix == PREFIX and (first, last) == (keys[0], keys[-1])
        return rows

    copied: list[Any] = []

    async def copy(conn: Any, found: list[Any]) -> int:
        copied.extend(found)
        return len(found)

    monkeypatch.setattr(state_copies, "page_keys", page_keys)
    monkeypatch.setattr(state_copies, "page_rows", page_rows)
    monkeypatch.setattr(pg_source_retirements, "copy", copy)

    assert _run(sources_boot.retirements_step(object(), _no_deletions)) == [1, 0]
    assert copied == [pg_source_retirements.values_of(ENTRY)]
    last = keys[-1]
    assert walked == [("", "", ""), (last.org, last.namespace, last.state_key)]
    # Each entry left behind is named, with repr for the one holding a NUL.
    assert "2 row(s) that do not parse or Postgres cannot store left in" in caplog.text
    assert repr((ORG, MIRROR, PREFIX + "not-an-id")) in caplog.text
    assert repr(("a\x00b", MIRROR, ENTRY.key)) in caplog.text


def test_the_queue_and_list_copies_leave_out_the_orgs_past_their_deletion_s_batches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH(strict=False)
    asyncio.run(source_retirements.write(ENTRY, pending=True, ch=ch))
    detail = ch.calls[0].rows[0]["detail"]
    rows = {
        PREFIX: [
            _state_row(ENTRY.key, "pending", detail),
            _state_row(ENTRY.key, "pending", detail, org="gone"),
        ],
        EXCLUSIONS_PREFIX: [
            _state_row(EXCLUSIONS_PREFIX + "docs", "", "[]", namespace=NS),
            _state_row(EXCLUSIONS_PREFIX + "docs", "", "[]", namespace=NS, org="gone"),
        ],
    }

    async def page_keys(after: Any, *, prefix: str, ch: Any) -> list[Any]:
        if after != ("", "", ""):
            return []
        return [
            state_copies.StateKey(r["org"], r["namespace"], r["state_key"], 1) for r in rows[prefix]
        ]

    async def page_rows(first: Any, last: Any, *, prefix: str, ch: Any) -> list[Any]:
        return rows[prefix]

    reads: list[str] = []

    async def past_batches() -> frozenset[str]:
        reads.append("read")
        return frozenset({"gone"})

    copied: list[Any] = []

    async def copy(conn: Any, found: list[Any]) -> int:
        copied.extend(found)
        return len(found)

    monkeypatch.setattr(state_copies, "page_keys", page_keys)
    monkeypatch.setattr(state_copies, "page_rows", page_rows)
    monkeypatch.setattr(pg_source_retirements, "copy", copy)
    monkeypatch.setattr(pg_source_exclusions, "copy", copy)

    assert _run(sources_boot.retirements_step(object(), past_batches)) == [1, 0]
    assert _run(sources_boot.exclusions_step(object(), past_batches)) == [1, 0]
    assert [found[0] for found in copied] == [ORG, ORG]
    assert reads == ["read", "read"]  # once a step, on its first page


def test_the_exclusion_copy_keeps_each_list_with_its_time_a_page_of_bytes(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    prefix = EXCLUSIONS_PREFIX
    names = ("docs", "wiki", "x\x00b")
    # The lists' lengths fill a page at the second: the third starts the next page.
    keys = [
        state_copies.StateKey(ORG, NS, prefix + "docs", 2),
        state_copies.StateKey(ORG, NS, prefix + "wiki", mode_steps.PAGE_BYTES - 2),
        state_copies.StateKey(ORG, NS, prefix + names[2], 1),
    ]
    rows = {
        "docs": _state_row(prefix + "docs", ENTRY.source_id, "[]", namespace=NS),
        "wiki": _state_row(prefix + "wiki", "", "", namespace=NS),
        names[2]: _state_row(prefix + names[2], "", "[]", namespace=NS),
    }
    walked: list[Any] = []

    async def page_keys(after: Any, *, prefix: str, ch: Any) -> list[Any]:
        assert prefix == EXCLUSIONS_PREFIX
        walked.append(after)
        return [k for k in keys if (k.org, k.namespace, k.state_key) > tuple(after)]

    async def page_rows(first: Any, last: Any, *, prefix: str, ch: Any) -> list[Any]:
        assert prefix == EXCLUSIONS_PREFIX
        return [rows[k.state_key.removeprefix(prefix)] for k in keys if first <= k <= last]

    copied: list[Any] = []

    async def copy(conn: Any, found: list[Any]) -> int:
        copied.extend(found)
        return len(found)

    monkeypatch.setattr(state_copies, "page_keys", page_keys)
    monkeypatch.setattr(state_copies, "page_rows", page_rows)
    monkeypatch.setattr(pg_source_exclusions, "copy", copy)

    # The third page finds no key and ends the step.
    assert _run(sources_boot.exclusions_step(object(), _no_deletions)) == [2, 0, 0]
    at = datetime(2026, 1, 2, 3, 4, 5)
    assert copied == [
        (ORG, NS, "docs", ENTRY.source_id, "[]", at),
        (ORG, NS, "wiki", "", "", at),
    ]
    assert walked == [
        ("", "", ""),
        (ORG, NS, prefix + "wiki"),
        (ORG, NS, prefix + names[2]),
    ]
    assert "1 row(s) Postgres cannot store left in ClickHouse" in caplog.text
    assert repr((ORG, NS, prefix + names[2])) in caplog.text


def test_the_queue_s_copy_reads_its_prefix_of_the_sync_state_table() -> None:
    first = state_copies.StateKey(ORG, MIRROR, ENTRY.key, 1)
    ch = RecordingCH(strict=False)
    asyncio.run(state_copies.page_keys(("", "", ""), prefix=PREFIX, ch=ch))
    asyncio.run(state_copies.page_rows(first, first, prefix=PREFIX, ch=ch))
    keys, rows = ch.calls
    for statement in (keys, rows):
        assert "FROM loom.code_index_state" in statement.sql
        assert "startsWith(state_key, {prefix:String})" in statement.sql
        assert statement.params["prefix"] == PREFIX
    assert "FINAL" not in keys.sql and "FINAL" in rows.sql


def test_the_namespace_erasure_deletes_the_queue_and_the_lists(
    fake_pg: FakePG, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        mutations, "current_saga", lambda: ("00000000-0000-4000-8000-000000000009", "step")
    )
    fake_pg.on("UPDATE loom.knowledge_sources", "UPDATE 1")
    fake_pg.on("DELETE FROM loom.knowledge_source_retirements", "DELETE 2")
    fake_pg.on("DELETE FROM loom.knowledge_source_exclusions", "DELETE 3")

    assert asyncio.run(steps_pg.retire_pg_sources_by_namespace(ORG, [NS, MIRROR])) == 6
    queue = [c for c in fake_pg.calls if "knowledge_source_retirements" in c[1]]
    lists = [c for c in fake_pg.calls if "knowledge_source_exclusions" in c[1]]
    ((_, queue_sql, queue_args),) = queue
    ((_, lists_sql, lists_args),) = lists
    # The queue's rows by their home, the table's namespace, as the replay counts them.
    for sql in (queue_sql, lists_sql):
        assert sql.endswith("WHERE org = $1 AND namespace = ANY($2::text[])")
    assert queue_args == lists_args == (ORG, [NS, MIRROR])
    # One transaction with the registry's retirement and the step's mark.
    assert {w for w, _, _ in fake_pg.calls} == {"tx"}
    assert any("erasure_ledger" in sql for sql in fake_pg.sql())


def test_a_pending_retirement_holds_its_home_in_the_one_in_use_statement(
    fake_pg: FakePG, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(mode_steps, "_passed", {s for _, s in steps_pg.PG_IN_USE_LIVE.values()})
    assert not asyncio.run(steps_pg.pg_holds_namespace(ORG, MIRROR))
    ((_, sql, args),) = fake_pg.calls
    table = "loom.knowledge_source_retirements"
    assert f"SELECT 1 FROM {table} WHERE org = $1 AND namespace = $2 UNION ALL" in sql
    assert "FROM loom.knowledge_source_exclusions" not in sql
    assert args == (ORG, MIRROR)


def test_the_tables_are_classified() -> None:
    for table in TABLES:
        assert table in steps_pg.PG_NO_MEMORY_CONTENT
        assert f"pg:{table}" not in steps_pg.PG_CENSUS
        assert steps_pg._STEP_ONLY[table] == ("pg_knowledge_sources.retire", "true")
        assert table.removeprefix("loom.") in authority_copy.TABLE_CLASSES
        assert table in {b.table for b in org_scope.PG_ORG_BATCHES}
    assert steps_pg._WRITE_TIMES["loom.knowledge_source_retirements"] == "queued_at"
    assert steps_pg._WRITE_TIMES["loom.knowledge_source_exclusions"] == "updated_at"
    assert steps_pg.PG_IN_USE_TABLES["loom.knowledge_source_retirements"] == ""
    assert "loom.knowledge_source_exclusions" not in steps_pg.PG_IN_USE_TABLES


def test_a_restore_replay_counts_the_later_queue_and_list_writes(fake_pg: FakePG) -> None:
    asyncio.run(
        steps_pg.pg_written_after(
            ORG,
            "namespace",
            [NS],
            datetime(2026, 1, 1, tzinfo=UTC),
            {"pg_knowledge_sources.retire"},
        )
    )
    (count,) = fake_pg.sql()
    for table, at in (
        ("loom.knowledge_source_retirements", "queued_at"),
        ("loom.knowledge_source_exclusions", "updated_at"),
    ):
        where = f"WHERE org = $1 AND namespace = ANY($2::text[]) AND {at} > $3 AND true)"
        assert f"FROM {table} t {where}" in count


def test_the_restore_reconcile_names_sources_by_their_sync_rows_alone(fake_pg: FakePG) -> None:
    """The lists rewind with a Postgres restore, so ClickHouse's lists name no source."""
    ch = RecordingCH(strict=False)
    asyncio.run(sources.sources_changed_since(datetime(2026, 1, 1), ch=ch))
    (statement,) = ch.calls
    assert "knowledge_source_exclusions" not in json.dumps(statement.params, default=str)
    assert "lists" not in statement.sql
