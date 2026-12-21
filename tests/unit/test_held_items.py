"""The held values of documents (`loom.knowledge_held_items`) and the deployment's hold
key (`loom.knowledge_hold_key`): the row builder writes every column, one row per value
with every place it stands, a preview that masks other values, the chunk of a place
found by bisection, the statements each read and delete send, every read paged past its
bound (a move and a carried revision included), and the key drawn once under its lease
and refused when it does not open.

The credential-shaped values are joined from parts while a test runs.
"""

from __future__ import annotations

import contextlib
import random
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.errors import OverloadedError
from server.core.secrets_at_rest import seal, unseal
from server.knowledge.app import move, screening
from server.knowledge.domain import screen
from server.knowledge.domain.chunking import Chunk
from server.knowledge.domain.screen import SecretSpan
from server.knowledge.store import held_items
from server.knowledge.store import hold_key as hold_key_store
from server.settings import settings
from tests.unit.schema_ddl import column_names

CLOUD = "AKIA" + "Q7" * 8
AUTHOR = {"agent": "a1", "user_id": "u1", "session_id": "s1", "source_class": "external"}
AT = datetime(2026, 1, 2, tzinfo=UTC)
HELD = "[secret held: cloud_key h1h1h1h1]"
TEXT = f"head {HELD} mid {HELD} tail"
P1 = (5, 5 + len(HELD))
P2 = (TEXT.index(HELD, P1[1]), TEXT.index(HELD, P1[1]) + len(HELD))


def _rows(**kw: Any) -> list[dict[str, Any]]:
    spans = [
        SecretSpan("cloud_key", 5, 25, "h1", "h1h1h1h1"),
        SecretSpan("cloud_key", 30, 50, "h1", "h1h1h1h1"),
    ]
    args: dict[str, Any] = {
        "text": TEXT,
        "org": "acme",
        "namespace": "eng",
        "source_uri": "docs/a.md",
        "revision": 3,
        "chunk_of": lambda place: 7,
        "author": AUTHOR,
        "actor": "human:dana",
        "source_name": "wiki",
        "at": AT,
    }
    return held_items.held_rows(spans, [P1, P2], ["sealed-1", "sealed-2"], **(args | kw))


def test_a_built_row_and_its_version_are_every_column_of_the_table() -> None:
    (row,) = _rows()
    assert sorted([*row, "version"]) == sorted(column_names("knowledge_held_items"))


def test_one_row_per_value_with_every_place_it_stands() -> None:
    (row,) = _rows()
    assert row["char_starts"] == [P1[0], P2[0]]
    assert row["sealed_span"] == "sealed-1" and row["chunk_idx"] == 7
    assert row["state"] == "held" and row["removed"] == 0
    assert (row["agent"], row["user_id"], row["session_id"]) == ("a1", "u1", "s1")
    assert row["actor"] == "human:dana" and row["source_class"] == "external"
    assert row["item_id"] == held_items.item_id("docs/a.md", "h1")
    assert len(row["item_id"]) == 24 and row["placeholder_ref"] == "h1h1h1h1"


def test_a_preview_keeps_placeholders_and_masks_any_other_value() -> None:
    text = f"before {CLOUD} {HELD} after"
    at = text.index(HELD)
    out = held_items.preview(text, (at, at + len(HELD)))
    assert HELD in out and CLOUD not in out


def test_a_row_placed_again_takes_the_new_texts_places_and_preview_and_keeps_its_value() -> None:
    (stored,) = _rows()
    carried = {k: stored[k] for k in ("org", "namespace", "source_uri", "item_id", "match_hmac")}
    carried["placeholder_ref"] = stored["placeholder_ref"]
    carried |= {k: stored[k] for k in ("kind", "source_name", "sealed_span", "held_at", "actor")}
    carried |= {k: stored[k] for k in ("agent", "user_id", "session_id", "source_class")}
    text = f"Ben: {HELD} later"
    at = text.index(HELD)
    (row,) = held_items.placed_again(
        [carried], {"h1h1h1h1": [(at, at + len(HELD))]}, text=text, revision=9, chunk_of=lambda _: 2
    )
    assert (row["revision"], row["chunk_idx"], row["char_starts"]) == (9, 2, [at])
    assert row["preview"] == text and "tail" not in row["preview"]
    assert (row["sealed_span"], row["held_at"], row["actor"]) == ("sealed-1", AT, "human:dana")
    assert sorted([*row, "version"]) == sorted(column_names("knowledge_held_items"))


def test_the_chunk_of_a_place_is_the_first_window_that_overlaps_it() -> None:
    chunks = [
        Chunk(idx=0, text="head [secret", char_start=0),
        Chunk(idx=1, text="held: cloud_key] mid", char_start=13),
    ]
    of = held_items.chunk_in(chunks)
    assert of(P1) == 0 and of((20, 25)) == 1 and of((900, 901)) == 0
    assert held_items.chunk_in(())(P1) == 0


def test_the_bisected_chunk_of_a_place_is_the_linear_walks() -> None:
    """Windows of any length that overlap, nest or leave gaps, in any order: the bisection
    answers what a walk over the windows by where they start answers."""
    rng = random.Random(7)
    for _ in range(200):
        chunks = [
            Chunk(idx=i, text="x" * rng.randint(1, 30), char_start=rng.randint(0, 200))
            for i in range(rng.randint(0, 12))
        ]
        ordered = sorted(chunks, key=lambda c: c.char_start)
        of = held_items.chunk_in(chunks)
        for _ in range(20):
            start = rng.randint(0, 240)
            place = (start, start + rng.randint(1, 40))
            walk = next(
                (
                    c.idx
                    for c in ordered
                    if c.char_start < place[1] and place[0] < c.char_start + len(c.text)
                ),
                0,
            )
            assert of(place) == walk


class _Client:
    def __init__(self, rows: list[dict[str, Any]] | None = None) -> None:
        self.rows = rows or []
        self.calls: list[tuple[str, Any, Any]] = []

    async def insert(self, table: str, rows: Any, settings: Any = None) -> None:
        self.calls.append(("insert", table, (rows, settings)))

    async def query_all(self, sql: str, params: Any = None, settings: Any = None) -> Any:
        self.calls.append(("query", sql, (params, settings)))
        return self.rows

    async def execute(self, sql: str, params: Any = None, **_: Any) -> None:
        self.calls.append(("execute", sql, params))


async def test_an_insert_stamps_one_version_past_the_namespace_and_waits_for_the_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    keys: list[Any] = []

    async def version(client: Any, table: str, key: Any) -> int:
        keys.append((table, key))
        return 41

    monkeypatch.setattr(held_items, "next_version", version)
    ch = _Client()
    await held_items.insert_held(_rows(), ch=ch)  # type: ignore[arg-type]
    (_, table, (rows, ins_settings)) = ch.calls[0]
    assert table == held_items.TABLE and rows[0]["version"] == 41
    assert ins_settings == {"async_insert": 0}
    assert keys == [(held_items.TABLE, {"org": "acme", "namespace": "eng"})]
    await held_items.insert_held([], ch=ch)  # type: ignore[arg-type]
    assert len(ch.calls) == 1


async def test_decisions_are_read_for_every_document_at_once_and_unknown_states_dropped() -> None:
    ch = _Client(
        [
            {"source_uri": "docs/a.md", "match_hmac": "h1", "state": "released"},
            {"source_uri": "docs/a.md", "match_hmac": "h2", "state": "x"},
            {"source_uri": "docs/b.md", "match_hmac": "h3", "state": "held"},
        ]
    )
    uris = ["docs/b.md", "docs/a.md"]
    out = await held_items.decisions_for("acme", "eng", uris, ch=ch)  # type: ignore[arg-type]
    assert out == {"docs/a.md": {"h1": "released"}, "docs/b.md": {"h3": "held"}}
    ((_, sql, (params, query_settings)),) = ch.calls
    assert "FINAL" in sql and "removed = 0" in sql and "source_uri IN {uris" in sql
    assert params["uris"] == ["docs/a.md", "docs/b.md"] and query_settings
    # a page in key order past the last key read, none read yet
    assert "ORDER BY source_uri, match_hmac LIMIT {limit:UInt32}" in sql
    assert (params["after_uri"], params["after_key"], params["limit"]) == ("", "", held_items._PAGE)


async def test_the_rows_a_text_keeps_are_read_by_their_placeholder_reference() -> None:
    ch = _Client([{"match_hmac": "h1", "placeholder_ref": "h1h1h1h1"}])
    out = await held_items.held_by_ref("acme", "eng", "docs/a.md", {"h1h1h1h1"}, ch=ch)  # type: ignore[arg-type]
    assert out == [{"match_hmac": "h1", "placeholder_ref": "h1h1h1h1"}]
    ((_, sql, (params, query_settings)),) = ch.calls
    assert "FINAL" in sql and "state = 'held'" in sql and "placeholder_ref IN {refs" in sql
    assert params["refs"] == ["h1h1h1h1"] and query_settings


async def test_retiring_keeps_the_values_each_text_still_holds_in_one_statement() -> None:
    ch = _Client()
    kept = {"docs/b.md": {"r2"}, "docs/a.md": ("r1", "r0")}
    await held_items.retire_absent("acme", "eng", kept, ch=ch)  # type: ignore[arg-type]
    ((_, sql, params),) = ch.calls
    assert sql.startswith("DELETE FROM loom.knowledge_held_items") and "state = 'held'" in sql
    assert "(source_uri, placeholder_ref) NOT IN" in sql
    assert params["uris"] == ["docs/a.md", "docs/b.md"]
    assert params["kept"] == [("docs/a.md", "r0"), ("docs/a.md", "r1"), ("docs/b.md", "r2")]
    # a text that holds no placeholder keeps nothing of its document
    await held_items.retire_absent("acme", "eng", {"docs/c.md": ()}, ch=ch)  # type: ignore[arg-type]
    assert ch.calls[-1][2]["kept"] == []


def test_a_read_row_carries_every_column_but_its_version() -> None:
    read = [c.strip() for c in held_items._ROW_COLUMNS.split(",")]
    assert sorted([*read, "version"]) == sorted(column_names("knowledge_held_items"))


async def test_the_rows_a_write_replaces_are_read_whole_by_their_keys() -> None:
    ch = _Client([{"match_hmac": "h1"}])
    keys = [("docs/b.md", "h2"), ("docs/a.md", "h1")]
    out = await held_items.stored_rows("acme", "eng", keys, ch=ch)  # type: ignore[arg-type]
    assert out == [{"match_hmac": "h1"}]
    ((_, sql, (params, query_settings)),) = ch.calls
    assert sql.startswith(f"SELECT {held_items._ROW_COLUMNS} FROM") and "FINAL" in sql
    assert "(source_uri, match_hmac) IN {keys" in sql and "removed = 0" in sql
    assert params["keys"] == sorted(keys) and query_settings


async def test_a_restore_puts_the_replaced_rows_back_and_deletes_the_new_ones(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def version(*_: Any) -> int:
        return 42

    monkeypatch.setattr(held_items, "next_version", version)
    (new,) = _rows()
    other = {**new, "match_hmac": "h2", "source_uri": "docs/b.md", "revision": 4}
    before = {**new, "revision": 2, "preview": "the live revision's"}
    ch = _Client()
    await held_items.restore([new, other], [before], ch=ch)  # type: ignore[arg-type]
    (_, _, (rows, _)), (_, sql, params) = ch.calls
    # the live revision's row back, past the one the failed write put over it
    assert [(r["revision"], r["preview"], r["version"]) for r in rows] == [
        (2, "the live revision's", 42)
    ]
    # the value no row held before goes, at the revision the write put it in at
    assert sql.startswith("DELETE FROM loom.knowledge_held_items")
    assert "(source_uri, match_hmac, revision) IN" in sql
    assert params["gone"] == [("docs/b.md", "h2", 4)]
    await held_items.restore([], [before], ch=ch)  # type: ignore[arg-type]
    assert len(ch.calls) == 2


async def test_a_moved_documents_rows_are_read_whole() -> None:
    ch = _Client([{"match_hmac": "h1", "state": "released"}])
    out = await held_items.rows_of("acme", "eng", "docs/a.md", ch=ch)  # type: ignore[arg-type]
    assert out == [{"match_hmac": "h1", "state": "released"}]
    ((_, sql, (params, query_settings)),) = ch.calls
    assert (
        "FINAL" in sql
        and "source_uri = {uri:String}" in sql
        and "state" not in sql.split("WHERE")[1]
    )
    assert params["uri"] == "docs/a.md" and query_settings


class _Pages(_Client):
    """The table as a statement reads it: the rows its filters match, in key order, past
    the keyset's last key, at most `limit` of them."""

    async def query_all(self, sql: str, params: Any = None, settings: Any = None) -> Any:
        self.calls.append(("query", sql, (params, settings)))
        after = (params["after_uri"], params["after_key"])
        rows = sorted(
            (r for r in self.rows if _matches(r, params)),
            key=lambda r: (r["source_uri"], r["match_hmac"]),
        )
        return [r for r in rows if (r["source_uri"], r["match_hmac"]) > after][: params["limit"]]


def _matches(row: dict[str, Any], params: dict[str, Any]) -> bool:
    return (
        row["source_uri"] in params.get("uris", [params.get("uri")])
        and ("refs" not in params or row["placeholder_ref"] in params["refs"])
        and ("refs" not in params or row["state"] == "held")
    )


def _values(n: int, uri: str = "docs/a.md") -> list[dict[str, Any]]:
    """`n` held rows of the document at `uri`, each its own value and reference."""
    (row,) = _rows(source_uri=uri)
    return [{**row, "match_hmac": f"h{i:03}", "placeholder_ref": f"{i:08x}"} for i in range(n)]


async def test_every_read_pages_past_its_bound_and_misses_no_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(held_items, "_PAGE", 2)
    rows = _values(5) + _values(3, "docs/b.md")
    ch = _Pages(rows)
    moved = await held_items.rows_of("acme", "eng", "docs/a.md", ch=ch)  # type: ignore[arg-type]
    assert [r["match_hmac"] for r in moved] == [f"h{i:03}" for i in range(5)]
    # three pages, each after the last key of the one before
    assert [c[2][0]["after_key"] for c in ch.calls] == ["", "h001", "h003"]
    refs = {r["placeholder_ref"] for r in rows}
    kept = await held_items.held_by_ref("acme", "eng", "docs/a.md", refs, ch=ch)  # type: ignore[arg-type]
    assert len(kept) == 5
    uris = ["docs/a.md", "docs/b.md"]
    decided = await held_items.decisions_for("acme", "eng", uris, ch=ch)  # type: ignore[arg-type]
    assert {uri: len(d) for uri, d in decided.items()} == {"docs/a.md": 5, "docs/b.md": 3}


async def test_a_move_and_a_carried_revision_keep_every_value_past_a_page(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """More held values than one statement reads: a move copies every one of them, and a
    later text that keeps every placeholder carries every one to its revision."""
    monkeypatch.setattr(held_items, "_PAGE", 2)
    stored = _values(5)
    ch = _Pages(stored)

    async def replaced(*_: Any) -> list[Any]:
        return []

    monkeypatch.setattr(held_items, "_default_client", lambda: ch)
    monkeypatch.setattr(held_items, "stored_rows", replaced)
    doc = SimpleNamespace(org="acme", namespace="eng", source_uri="docs/a.md")
    copy = await move._copy_held(doc, "ops", 9)  # type: ignore[arg-type]
    assert [(r["match_hmac"], r["namespace"], r["revision"]) for r in copy.rows] == [
        (f"h{i:03}", "ops", 9) for i in range(5)
    ]
    text = " ".join(f"[secret held: cloud_key {r['placeholder_ref']}]" for r in stored)
    s = screening.Screened(text, "", "", screen.NO_EDITS, (), (), (), (), 0, 0, False)
    args = {"org": "acme", "namespace": "eng", "source_uri": "docs/a.md", "revision": 4}
    rows = await screening.held_rows(
        s, chunk_of=lambda _: 0, author=AUTHOR, actor="sync", at=AT, **args
    )
    assert sorted(r["match_hmac"] for r in rows) == [f"h{i:03}" for i in range(5)]
    assert {r["revision"] for r in rows} == {4}


@dataclass
class _KeyStore:
    rows: list[str] = field(default_factory=list)
    leases: list[str] = field(default_factory=list)


@pytest.fixture
def key_store(monkeypatch: pytest.MonkeyPatch) -> _KeyStore:
    """The hold-key row as a list, the lease recorded, the process cache empty."""
    monkeypatch.setattr(settings, "jwt_secret", "unit-test-secret")
    store = _KeyStore()

    async def sealed_key() -> str | None:
        return store.rows[-1] if store.rows else None

    async def insert_key(sealed: str) -> None:
        store.rows.append(sealed)

    @contextlib.asynccontextmanager
    async def lease(name: str, **_: Any) -> AsyncIterator[None]:
        store.leases.append(name)
        yield

    monkeypatch.setattr(hold_key_store, "sealed_key", sealed_key)
    monkeypatch.setattr(hold_key_store, "insert_key", insert_key)
    monkeypatch.setattr(screening.leases, "cluster_lease", lease)
    monkeypatch.setattr(screening, "_hold_key", None)
    return store


async def test_the_key_is_drawn_once_under_its_lease_and_sealed(key_store: _KeyStore) -> None:
    key = await screening.hold_key()
    assert len(key) == 32 and len(key_store.rows) == 1
    assert bytes.fromhex(unseal(screening.HOLD_KEY_PURPOSE, key_store.rows[0])) == key
    assert key_store.leases == [screening.HOLD_KEY_LEASE]
    assert await screening.hold_key() == key  # read once per process
    screening._hold_key = None
    assert await screening.hold_key() == key  # the row is reused, no second draw
    assert len(key_store.rows) == 1 and len(key_store.leases) == 1


async def test_a_key_that_does_not_open_refuses_the_write(key_store: _KeyStore) -> None:
    key_store.rows.append(seal("another.purpose", "00" * 32))
    with pytest.raises(OverloadedError):
        await screening.hold_key()
    assert screening._hold_key is None
