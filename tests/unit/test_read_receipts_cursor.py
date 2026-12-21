"""Catch-up positions in the read record: one receipt of kind `code_catch_up` per kept
position, written and waited on only when the caller asks, under the token's subject and
no run, and read back as the highest version inside the table's TTL."""

from __future__ import annotations

import asyncio
import contextlib
import re
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import instances
from server.core.ch_writes import async_insert_settings
from server.erasure.store.predicates import RECEIPT_READER
from server.memory.app import read_receipts as rr
from server.memory.domain.read_receipts import CODE_CATCH_UP, MEMORY
from server.memory.store import read_receipts as store
from server.settings import settings
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, LocalCH, ddl

ROOT = Path(__file__).resolve().parents[2]


class _Ch:
    def __init__(self, answer: dict[str, Any] | None = None) -> None:
        self.answer = answer
        self.reads: list[tuple[str, dict[str, Any]]] = []
        self.inserts: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []

    async def query_one(self, sql: str, params: dict[str, Any], **_: Any) -> Any:
        self.reads.append((sql, params))
        return self.answer

    async def insert(self, table: str, rows: list[dict[str, Any]], *, settings: Any) -> None:
        self.inserts.append((table, rows, settings))


# ------------------------------------------------------------------- the store


def test_the_table_ttl_is_gone_and_the_retention_setting_bounds_the_watermark() -> None:
    migrations = ROOT / "schemas" / "migrations"
    [removal] = migrations.glob("*_read_receipts_remove_ttl.sql")
    # Alone in its file: the file's tolerance of a rerun's code 36 covers it and no other.
    statements = [s for s in removal.read_text().splitlines() if s and not s.startswith("--")]
    assert statements == ["ALTER TABLE loom.read_receipts REMOVE TTL;"]
    assert int(removal.name.split("_", 1)[0]) > store.MIGRATION_V2
    for sql in (removal, migrations / f"{store.MIGRATION_V2}_read_receipts_private.sql"):
        assert not re.findall(r"TTL ts \+ INTERVAL", sql.read_text())


def test_the_watermark_is_the_actors_highest_version_inside_the_ttl(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(settings, "retention_read_receipts_days", 365)
    ch = _Ch({"watermark": 42})
    got = asyncio.run(
        store.cursor_watermark("o", "code-acme", CODE_CATCH_UP, "prefix:src/", "alice", ch=ch)
    )
    assert got == 42
    [(sql, params)] = ch.reads
    assert "max(version)" in sql and "FINAL" not in sql
    assert "toIntervalDay({ttl:UInt32})" in sql
    assert params == {
        "org": "o",
        "ns": "code-acme",
        "kind": CODE_CATCH_UP,
        "key": "prefix:src/",
        "actor": "alice",
        "ttl": 365,
    }


@pytest.mark.parametrize("answer", [None, {"watermark": 0}, {"watermark": None}])
def test_no_receipt_is_position_zero(answer: dict[str, Any] | None) -> None:
    got = asyncio.run(store.cursor_watermark("o", "n", CODE_CATCH_UP, "k", "a", ch=_Ch(answer)))
    assert got == 0


def test_a_position_is_a_waited_insert(monkeypatch: pytest.MonkeyPatch) -> None:
    for batched in (True, False):
        monkeypatch.setattr(settings, "ch_batched_inserts", batched)
        ch = _Ch()
        asyncio.run(store.insert_cursor([{"org": "o"}], ch=ch))
        [(table, rows, sent)] = ch.inserts
        assert (table, rows, sent) == (store.TABLE, [{"org": "o"}], async_insert_settings())
        assert sent["wait_for_async_insert"] == 1


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
def test_the_watermark_reads_the_callers_own_positions_of_one_scope(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Run against the table: only the same org, namespace, kind, key and actor count,
    inside the receipt retention as set now, and the highest version wins whatever was
    written last."""
    monkeypatch.setattr(settings, "retention_read_receipts_days", 365)

    def receipt(version: int, **other: str) -> str:
        row = {
            "ts": "now() - INTERVAL 1 HOUR",
            "org": "'o'",
            "namespace": "'code-acme'",
            "kind": f"'{CODE_CATCH_UP}'",
            "item_key": "'prefix:src/'",
            "version": str(version),
            "operation": "'code.catch_up'",
            "actor": "'alice'",
            **other,
        }
        return (
            f"INSERT INTO loom.read_receipts ({', '.join(row)}) VALUES ({', '.join(row.values())})"
        )

    ch = LocalCH(
        ddl("read_receipts"),
        receipt(30),
        receipt(20, ts="now()"),  # an older position written later
        receipt(90, org="'o2'"),
        receipt(91, namespace="'code-other'"),
        receipt(92, kind=f"'{MEMORY}'"),
        receipt(93, item_key="'prefix:src/api/'"),
        receipt(94, actor="'bob'"),
        receipt(40, ts="now() - INTERVAL 300 DAY"),  # past the default 190, inside 365
        receipt(95, ts="now() - INTERVAL 366 DAY"),
    )
    read = store.cursor_watermark("o", "code-acme", CODE_CATCH_UP, "prefix:src/", "alice", ch=ch)
    assert asyncio.run(read) == 40
    other = store.cursor_watermark("o", "code-acme", CODE_CATCH_UP, "path:a.py", "alice", ch=ch)
    assert asyncio.run(other) == 0


# ------------------------------------------------------------------- the app


@pytest.fixture
def kept(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[list[dict[str, Any]]]]:
    """Receipts on, every live replica able to erase them, a token `Alice@Example.com`:
    the rows of each position insert."""
    from server.auth import context as auth_context
    from server.observability import genai

    batches: list[list[dict[str, Any]]] = []

    async def insert_cursor(rows: list[dict[str, Any]], **_: Any) -> None:
        batches.append(rows)

    monkeypatch.setattr(store, "insert_cursor", insert_cursor)
    monkeypatch.setattr(instances, "live_rows", lambda: [{"schema_version": store.MIGRATION_V2}])
    monkeypatch.setattr(settings, "read_receipts_enabled", True)
    token = SimpleNamespace(subject="Alice@Example.com", token_id="tok-1")
    monkeypatch.setattr(auth_context, "current_auth", lambda: token)
    monkeypatch.setattr(genai, "current_operation", lambda: "code.catch_up")
    yield batches


_INPUT = SimpleNamespace(org="o", namespace="code-acme", agent="claude-code", run_id="run-9")


def _note(position: int = 77, *, past_kept: bool = True) -> tuple[bool, str]:
    """`note_catch_up` of `position` for the scope `prefix:src/` of `code-acme`."""
    noted = rr.note_catch_up(
        _INPUT, "acme", "code-acme", "prefix:src/", position, past_kept=past_kept
    )
    return asyncio.run(noted)


def test_a_kept_position_is_one_receipt_of_the_subject_and_no_run(kept) -> None:
    """Inside a bound run, and for a request that names its own: no run's reads list a
    position."""
    from server.observability import run_context

    async def _go() -> Any:
        run_context.set_ledger_run("run-1")
        return await rr.note_catch_up(
            _INPUT, "acme", "code-acme", "prefix:src/", 77, past_kept=True
        )

    assert asyncio.run(_go()) == (True, "")
    [[row]] = kept
    assert {k: row[k] for k in ("org", "namespace", "kind", "item_key", "version")} == {
        "org": "acme",
        "namespace": "code-acme",
        "kind": CODE_CATCH_UP,
        "item_key": "prefix:src/",
        "version": 77,
    }
    assert (row["run_id"], row["actor"], row["token_id"], row["operation"]) == (
        "-",
        "Alice@Example.com",
        "tok-1",
        "code.catch_up",
    )
    assert (row["agent"], row["as_of_ns"], row["content_sha256"]) == ("claude-code", 0, "")


def test_no_position_is_kept_with_receipts_off(kept, monkeypatch) -> None:
    monkeypatch.setattr(settings, "read_receipts_enabled", False)
    got = _note()
    assert got == (False, "receipts_off") and kept == []


def test_no_position_is_kept_while_a_replica_cannot_erase_it(kept, monkeypatch) -> None:
    monkeypatch.setattr(
        instances, "live_rows", lambda: [{"schema_version": store.MIGRATION_V2 - 1}]
    )
    got = _note()
    assert got == (False, "replicas_behind") and kept == []


def test_a_failed_insert_is_named_and_does_not_raise(kept, monkeypatch, caplog) -> None:
    from server.observability import degradations

    noted: list[tuple[str, str]] = []

    async def failed(rows: Any, **_: Any) -> None:
        raise RuntimeError("insert refused")

    monkeypatch.setattr(store, "insert_cursor", failed)
    monkeypatch.setattr(
        degradations, "partial", lambda area, effect, e: noted.append((area, effect))
    )
    with caplog.at_level("WARNING", logger=rr.__name__):
        got = _note()
    assert got == (False, "write_failed")
    assert noted == [("code_catch_up", "cursor_write_failed")]
    assert "catch-up position of code-acme not kept" in caplog.text


@pytest.mark.parametrize(
    ("position", "got"),
    [(40, (False, "already_past")), (50, (False, "already_past")), (51, (True, ""))],
)
def test_a_position_not_past_the_kept_one_is_not_written(
    kept, monkeypatch, position: int, got: tuple[bool, str]
) -> None:
    """A list from a date or a commit can end before the caller's position: that
    position stays, and the answer says so instead of claiming the older one."""
    asked: list[str] = []

    async def watermark(org: str, namespace: str, item_key: str) -> int:
        asked.append(item_key)
        return 50

    monkeypatch.setattr(rr, "catch_up_watermark", watermark)
    assert _note(position, past_kept=False) == got
    assert asked == ["prefix:src/"]
    assert [row["version"] for batch in kept for row in batch] == ([position] if got[0] else [])


def test_a_list_from_the_kept_position_is_written_without_reading_it(kept, monkeypatch) -> None:
    async def unread(*_: Any) -> int:
        raise AssertionError("read the position the list started after")

    monkeypatch.setattr(rr, "catch_up_watermark", unread)
    assert _note(past_kept=True) == (True, "")
    assert len(kept) == 1


def test_a_failed_read_of_the_kept_position_writes_nothing(kept, monkeypatch) -> None:
    async def failed(*_: Any) -> int:
        raise RuntimeError("read refused")

    monkeypatch.setattr(rr, "catch_up_watermark", failed)
    assert _note(past_kept=False) == (False, "write_failed") and kept == []


def test_the_position_is_read_for_the_subject_that_keeps_it(kept, monkeypatch) -> None:
    asked: list[tuple[Any, ...]] = []
    scopes: list[str] = []

    async def watermark(*args: Any, **_: Any) -> int:
        asked.append(args)
        return 5

    @contextlib.contextmanager
    def own_write_reads() -> Iterator[None]:
        scopes.append("in")
        yield

    monkeypatch.setattr(store, "cursor_watermark", watermark)
    monkeypatch.setattr(rr, "own_write_reads", own_write_reads)
    assert asyncio.run(rr.catch_up_watermark("acme", "code-acme", "path:a.py")) == 5
    assert asked == [("acme", "code-acme", CODE_CATCH_UP, "path:a.py", "Alice@Example.com")]
    assert scopes == ["in"]  # read with sequential consistency, after a write elsewhere
    monkeypatch.setattr(settings, "read_receipts_enabled", False)
    assert asyncio.run(rr.catch_up_watermark("acme", "code-acme", "path:a.py")) == 0
    assert len(asked) == 1


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
@pytest.mark.parametrize("erased", ["Alice@Example.com", "alice@example.com"])
def test_a_users_erasure_matches_the_position_by_its_subject(
    kept, monkeypatch, tmp_path, erased: str
) -> None:
    """Run against the table: the user erasure's receipt step (`RECEIPT_READER`, bound
    to the spellings the saga reads for the user) finds the position kept under the
    token's subject, whichever case the erasure names it in, and no other user's."""
    from server.auth import aliases
    from server.erasure.app.saga_steps import folded_spellings

    async def no_ties(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return []

    ch = KeptCH(tmp_path, ddl("read_receipts"))
    monkeypatch.setattr(store, "insert_cursor", lambda rows, **_: ch.insert(store.TABLE, rows))
    monkeypatch.setattr(aliases, "_rows", no_ties)
    noted = rr.note_catch_up(_INPUT, "acme", "code-acme", "prefix:src/", 77, past_kept=True)
    assert asyncio.run(noted) == (True, "")

    def matched(user: str) -> int:
        spellings = asyncio.run(folded_spellings("acme", user))
        sql = f"SELECT count() AS n FROM {store.TABLE} WHERE {RECEIPT_READER}"
        return int(asyncio.run(ch.query_one(sql, {"spellings": spellings}))["n"])

    assert matched(erased) == 1
    assert matched("bob@example.com") == 0
