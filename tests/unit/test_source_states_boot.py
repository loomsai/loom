"""The copy of the document sources' ClickHouse sync rows into Postgres before a process
serves in Postgres mode (server/knowledge/app/source_states_boot.py): only
`knowledge_source:` rows, each filed under the source it was last written for, a page at
a time with its record, resumable, deleting nothing from ClickHouse; nothing under
ClickHouse-only."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.core import mode_steps, pg, pg_cursors
from server.core.ch import sequential_reads_active
from server.knowledge.app import source_states_boot
from server.knowledge.domain.sources import SYNC_STATE_CONSUMER, SYNC_STATE_COPY
from server.knowledge.store import source_state_copies as copies
from tests.unit import clickhouse_local

ORG = "acme"
SID = "11111111-1111-4111-8111-111111111111"
WRITTEN = datetime(2026, 11, 1, 10, 0, 0)


def _row(ns: str, key: str, detail: dict[str, Any] | str, **kw: Any) -> dict[str, Any]:
    text = detail if isinstance(detail, str) else json.dumps(detail)
    return {
        "org": kw.get("org", ORG),
        "namespace": ns,
        "state_key": key,
        "state_value": kw.get("value", "2026-10-01T00:00:00Z"),
        "detail": text,
        "updated_at": kw.get("updated_at", WRITTEN),
    }


class CH:
    """`code_index_state` and `knowledge_sources` as the copy reads them; each statement
    must run under sequential_reads(), and none may delete."""

    def __init__(self) -> None:
        self.states: list[dict[str, Any]] = []
        self.registry: list[dict[str, Any]] = []
        self.statements: list[str] = []

    def _key(self, r: dict[str, Any]) -> tuple[str, str, str]:
        return (r["org"], r["namespace"], r["state_key"])

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        assert sequential_reads_active(), sql
        assert "DELETE" not in sql.upper()
        self.statements.append(sql)
        p = params or {}
        rows = sorted(
            (r for r in self.states if r["state_key"].startswith("knowledge_source:")),
            key=self._key,
        )
        if "length(detail) AS size" in sql:
            after = (p["org"], p["ns"], p["key"])
            found = [r for r in rows if self._key(r) > after][: mode_steps.PAGE_ROWS]
            return [{**r, "size": len(r["detail"])} for r in found]
        if "FROM loom.code_index_state" in sql:
            low, high = (p["o1"], p["n1"], p["k1"]), (p["o2"], p["n2"], p["k2"])
            return [r for r in rows if low <= self._key(r) <= high]
        assert "FROM loom.knowledge_sources" in sql
        low2, high2 = (p["o1"], p["n1"]), (p["o2"], p["n2"])
        return [r for r in self.registry if low2 <= (r["org"], r["namespace"]) <= high2]


class Postgres:
    """loom.cursors and loom.cursor_entries as the copy writes them."""

    def __init__(self) -> None:
        self.heads: dict[tuple[str, str, str], pg_cursors.Row] = {}
        self.members: dict[tuple[str, str, str], dict[str, dict[str, str]]] = {}
        self.record = ""
        self.pages = 0
        self.locks = 0
        self.fail_after_pages: int | None = None

    async def execute(self, sql: str, *args: Any) -> str:
        assert "pg_advisory_lock" in sql and args == (f"loom.cursors/{SYNC_STATE_COPY}",)
        self.locks += 1
        return "SELECT 1"

    async def read_record(self, conn: Any, record: str) -> str:
        assert record == SYNC_STATE_COPY
        return self.record

    async def copy_page(
        self,
        conn: Any,
        consumer: str,
        heads: list[tuple[tuple[str, str, str], pg_cursors.Row]],
        *,
        record: str,
        position: str,
    ) -> tuple[int, int]:
        assert consumer == SYNC_STATE_CONSUMER and record == SYNC_STATE_COPY
        if self.fail_after_pages is not None and self.pages >= self.fail_after_pages:
            raise ConnectionError("cut")
        new = [(key, row) for key, row in heads if key not in self.heads]
        for key, row in new:
            self.heads[key] = row
            self.members[key] = {m: dict(e) for m, e in row.members.items()}
        self.record = position
        self.pages += 1
        return len(new), sum(len(e) for _, row in new for e in row.members.values())


@pytest.fixture
def boot(monkeypatch: pytest.MonkeyPatch) -> tuple[CH, Postgres]:
    ch, store = CH(), Postgres()

    @asynccontextmanager
    async def session() -> AsyncIterator[Any]:
        yield store

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "migration_session", session)
    monkeypatch.setattr(pg_cursors, "copy_position", store.read_record)
    monkeypatch.setattr(pg_cursors, "copy_page", store.copy_page)
    return ch, store


async def test_only_sync_rows_are_copied_each_under_its_source(boot: tuple[CH, Postgres]) -> None:
    ch, store = boot
    detail = {"status": "ok", "mined": {"gdrive://a": "r1", "gdrive://b": "r2"}}
    ch.states = [
        _row("docs", "knowledge_source:drive", detail),
        _row("docs", "knowledge_source:gone", {"status": "ok"}),
        _row("docs", "knowledge_source:readded", {"status": "ok", "mined": {"x": "r"}}),
        _row("loom-mirror-1", f"knowledge_source:{SID}", {"status": "ok"}),
        _row("docs", "knowledge_source_request:drive", "", value="pending"),
        _row("docs", f"knowledge_source_retire:{SID}", "{}"),
        _row("docs", "knowledge_source_exclusions:drive", "{}"),
        _row("docs", "git_head", "", value="abc"),
    ]
    added_later = WRITTEN + timedelta(days=3)
    ch.registry = [
        {"org": ORG, "namespace": "docs", "name": "drive", "source_id": SID, "created_at": WRITTEN},
        # Removed and added again after the row's last write: its reset went to Postgres.
        {
            "org": ORG,
            "namespace": "docs",
            "name": "readded",
            "source_id": "new",
            "created_at": added_later,
        },
    ]
    assert await source_states_boot.copy_at_boot(ch) == 4
    assert set(store.heads) == {
        (ORG, "docs", "drive"),
        (ORG, "docs", "gone"),
        (ORG, "docs", "readded"),
        (ORG, "loom-mirror-1", SID),
    }
    assert store.heads[(ORG, "docs", "drive")].source_id == SID
    assert store.heads[(ORG, "docs", "gone")].source_id == "gone"
    assert store.heads[(ORG, "docs", "readded")].source_id == "readded"
    assert store.heads[(ORG, "loom-mirror-1", SID)].source_id == SID
    assert len(store.members[(ORG, "docs", "drive")]["mined"]) == 2
    assert json.loads(store.heads[(ORG, "docs", "drive")].detail) == {"status": "ok"}
    assert store.heads[(ORG, "docs", "drive")].value == "2026-10-01T00:00:00Z"
    assert store.record == pg_cursors.DONE


async def test_a_registry_row_created_within_the_lease_of_the_reset_takes_the_row(
    boot: tuple[CH, Postgres],
) -> None:
    ch, store = boot
    ch.states = [_row("docs", "knowledge_source:drive", {"status": ""})]
    ch.registry = [
        {
            "org": ORG,
            "namespace": "docs",
            "name": "drive",
            "source_id": SID,
            "created_at": WRITTEN + timedelta(seconds=30),
        }
    ]
    await source_states_boot.copy_at_boot(ch)
    assert store.heads[(ORG, "docs", "drive")].source_id == SID


async def test_escapes_postgres_text_refuses_are_copied(boot: tuple[CH, Postgres]) -> None:
    ch, store = boot
    text = '{"status": "ok", "error": "a\\u0000b\\udc80", "mined": {"x\\u0000": "r"}}'
    ch.states = [_row("docs", "knowledge_source:drive", text)]
    await source_states_boot.copy_at_boot(ch)
    row = store.heads[(ORG, "docs", "drive")]
    assert "\\u0000" in row.detail and "\\udc80" in row.detail
    [member] = store.members[(ORG, "docs", "drive")]["mined"].values()
    assert member == '"x\\u0000":"r"'


async def test_a_head_postgres_holds_is_kept_with_its_members(boot: tuple[CH, Postgres]) -> None:
    ch, store = boot
    kept = pg_cursors.Row(source_id=SID, detail='{"status": "ok"}')
    store.heads[(ORG, "docs", "drive")] = kept
    store.members[(ORG, "docs", "drive")] = {}
    ch.states = [_row("docs", "knowledge_source:drive", {"status": "old", "mined": {"a": "r"}})]
    assert await source_states_boot.copy_at_boot(ch) == 0
    assert store.heads[(ORG, "docs", "drive")] is kept
    assert store.members[(ORG, "docs", "drive")] == {}


def test_a_page_ends_at_its_bytes_and_a_larger_row_is_a_page_alone() -> None:
    def page(*sizes: int, limit: int = mode_steps.PAGE_BYTES) -> list[int]:
        return mode_steps.page_of(((i, size) for i, size in enumerate(sizes)), limit)

    half = mode_steps.PAGE_BYTES // 2
    assert page(half, half, 1) == [0, 1]
    assert page(mode_steps.PAGE_BYTES * 2, 1) == [0]
    assert len(page(*[10] * mode_steps.PAGE_ROWS)) == mode_steps.PAGE_ROWS
    # The bound is the caller's: a smaller one cuts sooner.
    assert page(3, 3, 3, limit=6) == [0, 1]
    assert page(7, 1, limit=6) == [0]


async def test_a_cut_copy_goes_on_after_its_record_and_ends_once(boot: tuple[CH, Postgres]) -> None:
    ch, store = boot
    ch.states = [_row("docs", f"knowledge_source:s{i:04d}", {"status": "ok"}) for i in range(1200)]
    store.fail_after_pages = 1
    with pytest.raises(ConnectionError):
        await source_states_boot.copy_at_boot(ch)
    assert len(store.heads) == 500
    assert json.loads(store.record) == [ORG, "docs", "knowledge_source:s0499"]
    store.fail_after_pages = None
    assert await source_states_boot.copy_at_boot(ch) == 700
    assert store.record == pg_cursors.DONE
    ch.statements.clear()
    assert await source_states_boot.copy_at_boot(ch) == 0
    assert ch.statements == [] and store.locks == 3


async def test_names_postgres_cannot_store_are_skipped(boot: tuple[CH, Postgres]) -> None:
    ch, store = boot
    ch.states = [
        _row("bad\x00ns", "knowledge_source:drive", {"status": "ok"}),
        _row("docs", "knowledge_source:drive", {"status": "ok"}),
    ]
    assert await source_states_boot.copy_at_boot(ch) == 1
    assert set(store.heads) == {(ORG, "docs", "drive")}
    assert store.record == pg_cursors.DONE


async def test_clickhouse_only_sends_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)

    class Refusing:
        async def query_all(self, sql: str, params: Any = None) -> Any:
            raise AssertionError(sql)

    assert await source_states_boot.copy_at_boot(Refusing()) == 0


def test_loom_migrate_runs_the_copy_once_its_files_applied(monkeypatch: pytest.MonkeyPatch) -> None:
    import argparse

    from server.cli import _ch, serve
    from server.core.schema import migrate

    copied: list[bool] = []
    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(migrate, "main", lambda *a, **k: 0)
    monkeypatch.setattr(_ch, "run_postgres_copies", lambda **_: copied.append(True) or 0)

    def args(**kw: Any) -> argparse.Namespace:
        base = {
            "status": False,
            "dry_run": False,
            "target": None,
            "migrations_dir": None,
            "discard_failed_model_change": False,
        }
        flags = {flag.replace("-", "_"): False for flag, _ in serve._MIGRATE_STORE_TRUE}
        return argparse.Namespace(**{**flags, **base, **kw})

    assert serve._cmd_migrate(args()) == 0
    assert copied == [True]
    assert serve._cmd_migrate(args(status=True)) == 0
    assert serve._cmd_migrate(args(dry_run=True)) == 0
    assert copied == [True]


async def test_a_copied_detail_reads_back_as_the_row_held_it(boot: tuple[CH, Postgres]) -> None:
    """After a copy, the read a turn starts from answers the 1.4 row's detail."""
    from server.knowledge.store import sources as store

    ch, pgs = boot
    detail = {"status": "ok", "checks_held": {"a": 1}, "file_waits": {"a": ["r", 1, "x"]}}
    ch.states = [_row("docs", "knowledge_source:drive", detail)]
    ch.registry = [
        {"org": ORG, "namespace": "docs", "name": "drive", "source_id": SID, "created_at": WRITTEN}
    ]
    await source_states_boot.copy_at_boot(ch)
    row = pgs.heads[(ORG, "docs", "drive")]
    members = sorted(
        (name, text)
        for name, held in pgs.members[(ORG, "docs", "drive")].items()
        for text in held.values()
    )
    assert json.loads(store.spliced(row.detail, members)) == detail
    assert row.last_synced_at is None and row.status == "ok"


class LocalCH:
    """`code_index_state` and `knowledge_sources` on clickhouse-local, each key's versions
    in their own part so the copy's key read sees them unmerged."""

    _STATES = (
        "INSERT INTO loom.code_index_state (org, namespace, state_key, detail, version) VALUES "
        "('a', 'docs', 'git_head', '', 1), ('a', 'docs', 'knowledge_source:x', 'xx', 1), "
        "('a', 'docs', 'knowledge_source:y', 'y', 1), ('a', 'eng', 'knowledge_source:z', '', 1), "
        "('b', 'docs', 'knowledge_source:w', '', 1)"
    )
    _NEWER = (
        "INSERT INTO loom.code_index_state (org, namespace, state_key, detail, version) "
        "VALUES ('a', 'docs', 'knowledge_source:y', 'yyyy', 2)"
    )
    _REGISTRY = (
        "INSERT INTO loom.knowledge_sources (org, namespace, name, source_id, kind) VALUES "
        f"('a', 'docs', 'x', '{SID}', 'gdrive'), ('a', 'eng', 'z', '{SID}', 'gdrive'), "
        f"('b', 'docs', 'w', '{SID}', 'gdrive')"
    )

    def __init__(self) -> None:
        self.sent: list[tuple[str, dict[str, Any]]] = []

    def run(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        setup = [
            clickhouse_local.ddl("code_index_state"),
            "SYSTEM STOP MERGES loom.code_index_state",
            self._STATES,
            self._NEWER,
            clickhouse_local.ddl("knowledge_sources"),
            self._REGISTRY,
        ]
        return clickhouse_local.run(setup, sql, params)

    async def query_all(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        self.sent.append((sql, params or {}))
        return self.run(sql, params or {})


@pytest.mark.skipif(clickhouse_local.CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_reads_walk_the_sorting_key_a_page_at_a_time(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The bounds spelled out by column select what the tuple comparisons would: the key
    read past a key, the rows of a page's range and the registry rows of its namespaces."""
    ch = LocalCH()
    monkeypatch.setattr(copies, "PAGE_ROWS", 3)
    first = await copies.page_keys(("", "", ""), ch=ch)
    # Three rows read: x, and y's two versions, which count once at the longer detail.
    assert [(k.state_key, k.size) for k in first] == [
        ("knowledge_source:x", 2),
        ("knowledge_source:y", 4),
    ]
    rest = await copies.page_keys(("a", "docs", "knowledge_source:y"), ch=ch)
    assert [(k.org, k.namespace, k.state_key) for k in rest] == [
        ("a", "eng", "knowledge_source:z"),
        ("b", "docs", "knowledge_source:w"),
    ]
    rows = await copies.page_rows(first[0], first[-1], ch=ch)
    assert [(r["state_key"], r["detail"]) for r in rows] == [
        ("knowledge_source:x", "xx"),
        ("knowledge_source:y", "yyyy"),
    ]
    rows = await copies.page_rows(rest[0], rest[-1], ch=ch)
    assert [(r["org"], r["state_key"]) for r in rows] == [
        ("a", "knowledge_source:z"),
        ("b", "knowledge_source:w"),
    ]
    registered = await copies.registered(first[0], rest[0], ch=ch)
    assert sorted(registered) == [("a", "docs", "x"), ("a", "eng", "z")]
    # Each read's bounds reach the primary key, which a tuple comparison does not.
    for sql, params in ch.sent:
        plan = "\n".join(r["explain"] for r in ch.run(f"EXPLAIN indexes = 1 {sql}", params))
        assert "(org in" in plan, plan
