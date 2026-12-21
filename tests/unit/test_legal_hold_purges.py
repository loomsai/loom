"""The purges a legal hold keeps from a held document: the retired-version purge, the
purge of old tombstones of what documents derive, and the original-blob sweep. Each
reads which namespaces hold anything once per batch and org, and adds the hold filter
only in those; holds that cannot be read keep everything of their org."""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from datetime import datetime
from typing import Any

import pytest

from server.knowledge.app import legal_holds
from server.knowledge.domain.legal_holds import HoldsUnreadable, held_params
from server.knowledge.store import document_purge as purge_store
from server.knowledge.store import retired_purge as store
from server.knowledge.workers import blob_gc
from server.knowledge.workers import retired_purge as worker
from server.workers import pass_context

NOW = datetime(2030, 1, 1, 12, 0, 0)
HELD_PREDICATE = "(namespace, source_uri) NOT IN ("


class _Client:
    """A ClickHouse client noting each statement; reads answer `rows` by a needle."""

    def __init__(self, rows: dict[str, list[dict[str, Any]]] | None = None) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.rows = rows or {}
        self.fail: str = ""  # a needle whose statement raises

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {})))
        if self.fail and self.fail in sql:
            raise RuntimeError("legal hold target of an unknown kind")
        return next((r for k, r in self.rows.items() if k in sql), [])


def _held_reads(monkeypatch: pytest.MonkeyPatch, answers: dict[str, Any]) -> list[tuple]:
    """`namespaces_with_active_holds`, answering per org a set or raising for None."""
    reads: list[tuple] = []

    async def read(org: str, namespaces: Sequence[str] | None = None) -> set[str]:
        reads.append((org, None if namespaces is None else sorted(namespaces)))
        got = answers.get(org, set())
        if got is None:
            raise HoldsUnreadable("ReadTimeout")
        return set(got)

    monkeypatch.setattr(legal_holds, "namespaces_with_active_holds", read)
    return reads


# ---- the retired-version purge ----


def _purgeable(held: bool) -> tuple[str, dict[str, Any]]:
    client = _Client()
    asyncio.run(
        store.purgeable_documents(
            client,  # type: ignore[arg-type]
            "o",
            "n",
            ["u1"],
            deleted_before=NOW,
            written_before=1,
            holds=held_params("o", ["n"], owners={}) if held else None,
        )
    )
    ((sql, params),) = client.calls
    return sql, params


def test_a_held_namespaces_purgeable_read_leaves_out_held_documents() -> None:
    sql, params = _purgeable(True)
    assert HELD_PREDICATE in sql and "loom.legal_holds" in sql and params["held_ns"] == ["n"]
    sql, params = _purgeable(False)
    assert "loom.legal_holds" not in sql and "held_ns" not in params


class _Batch(_Client):
    """The walk's one batch over two orgs, every address purgeable."""

    def __init__(self, keys: list[tuple[str, str, str, str, int]]) -> None:
        super().__init__()
        self.keys = keys

    async def query_all(self, sql: str, params: Any = None, **_: Any) -> list[dict[str, Any]]:
        self.calls.append((sql, dict(params or {})))
        if "FROM loom.chunk_supersessions FINAL" in sql:
            names = ("org", "namespace", "embedding_model", "source_uri", "doc_version")
            after = [k for k in self.keys if k > tuple(params["after"])]
            return [dict(zip(names, k, strict=True)) for k in after[: params["batch"]]]
        if "FROM loom.discussion_turns" in sql:
            return []
        if "FROM loom.documents FINAL" in sql:
            return [{"source_uri": u, "revision": 0, "deleted": False} for u in params["uris"]]
        return []

    async def query_one(self, sql: str, params: Any = None, **_: Any) -> dict[str, Any]:
        self.calls.append((sql, dict(params or {})))
        if "system.mutations" in sql:
            return {"n": 0}
        if "chunk_terms" in sql:
            return {"n": 0}
        return {"ids": list(range(len((params or {}).get("rows", []))))}

    async def execute(self, sql: str, params: Any = None, **_: Any) -> None:
        self.calls.append((sql, dict(params or {})))
        if sql.startswith("DELETE FROM loom.chunk_supersessions"):
            gone = {(params["org"], params["namespace"], *r) for r in params["rows"]}
            self.keys = [k for k in self.keys if k not in gone]

    def purgeable_reads(self) -> list[tuple[str, str, bool]]:
        return [
            (p["org"], p["namespace"], HELD_PREDICATE in sql)
            for sql, p in self.calls
            if "FROM loom.documents FINAL" in sql
        ]


def _keys() -> list[tuple[str, str, str, str, int]]:
    return [
        ("a", "held", "m", "u1", 1),
        ("a", "open", "m", "u2", 1),
        ("b", "other", "m", "u3", 1),
    ]


def test_one_hold_read_per_org_and_the_filter_only_where_a_hold_is(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    reads = _held_reads(monkeypatch, {"a": {"held"}})
    table = _Batch(_keys())
    asyncio.run(worker.purge(table, now=NOW, window_s=86400))  # type: ignore[arg-type]
    assert reads == [("a", ["held", "open"]), ("b", ["other"])]
    assert table.purgeable_reads() == [
        ("a", "held", True),
        ("a", "open", False),
        ("b", "other", False),
    ]


def test_unread_holds_purge_nothing_of_that_org(monkeypatch: pytest.MonkeyPatch) -> None:
    _held_reads(monkeypatch, {"a": None})
    table = _Batch(_keys())
    ctx = pass_context.begin(worker.WORKER)
    try:
        result = asyncio.run(worker.purge(table, now=NOW, window_s=86400))  # type: ignore[arg-type]
    finally:
        pass_context.clear()
    assert [p[:2] for p in table.purgeable_reads()] == [("b", "other")]
    assert [k[1] for k in table.keys] == ["held", "open"] and result.kept == 2
    assert ctx.count == 1


def test_a_failing_held_read_keeps_that_namespace_and_the_next_runs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _held_reads(monkeypatch, {"a": {"held"}})
    table = _Batch(_keys())
    real = table.query_all

    async def query_all(sql: str, params: Any = None, **kw: Any) -> list[dict[str, Any]]:
        if "loom.legal_holds" in sql:
            raise RuntimeError("legal hold target of an unknown kind")
        return await real(sql, params, **kw)

    table.query_all = query_all  # type: ignore[method-assign]
    ctx = pass_context.begin(worker.WORKER)
    try:
        asyncio.run(worker.purge(table, now=NOW, window_s=86400))  # type: ignore[arg-type]
    finally:
        pass_context.clear()
    assert [k[1] for k in table.keys] == ["held"] and ctx.count == 1


# ---- old tombstones of what documents derive ----


def test_purge_page_names_held_documents_only_with_held_namespaces() -> None:
    client = _Client()
    table = "loom.document_parses"

    async def go() -> None:
        await purge_store.purge_page("o", table, None, ch=client)  # type: ignore[arg-type]
        holds = held_params("o", ["n"], owners={})
        await purge_store.purge_page("o", table, None, holds=holds, ch=client)  # type: ignore[arg-type]

    asyncio.run(go())
    (plain, _), (held, params) = client.calls
    assert HELD_PREDICATE not in plain and "loom.legal_holds" not in plain
    assert HELD_PREDICATE in held and params["held_ns"] == ["n"] and params["org"] == "o"


def test_unread_holds_skip_the_orgs_tombstones(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when an org whose holds cannot be read loses a tombstone, or when the hold
    parameters are read again for each page rather than once for the org's walk."""
    reads = _held_reads(monkeypatch, {"a": None, "b": {"n"}})
    pages: list[tuple[str, str, Any]] = []
    bound: list[tuple[str, list[str]]] = []

    async def orgs(*, ch: Any = None) -> list[str]:
        return ["a", "b"]

    async def params(org: str, namespaces: Sequence[str]) -> dict[str, Any]:
        bound.append((org, list(namespaces)))
        return held_params(org, namespaces, owners={})

    async def page(org: str, table: str, after: Any, *, holds: Any = None, ch: Any = None):
        pages.append((org, table, holds))
        return None, 0

    class _Cursor:
        def __init__(self, *a: Any, **k: Any) -> None:
            pass

        async def read(self) -> dict[str, Any]:
            return {}

    monkeypatch.setattr(worker.documents, "document_orgs", orgs)
    monkeypatch.setattr(legal_holds, "held_params_of", params)
    monkeypatch.setattr(worker.document_purge, "purge_page", page)
    monkeypatch.setattr(worker, "Cursor", _Cursor)
    monkeypatch.setattr(worker, "_tombstone_turns", iter([0]))
    ctx = pass_context.begin(worker.WORKER)
    try:
        asyncio.run(worker.purge_document_tombstones(object(), until=float("inf")))  # type: ignore[arg-type]
    finally:
        pass_context.clear()
    assert reads == [("a", None), ("b", None)] and ctx.count == 1
    assert {p[0] for p in pages} == {"b"} and all(p[2]["held_ns"] == ["n"] for p in pages)
    assert len(pages) == len(purge_store.DOCUMENT_KEYS) and bound == [("b", ["n"])]


# ---- the original-blob sweep ----


def test_the_sweep_skips_a_held_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    reads = _held_reads(monkeypatch, {"a": {"held"}, "b": None})
    swept: list[tuple[str, str]] = []

    async def namespaces(after: Any, limit: int) -> list[tuple[str, str]]:
        return [("a", "held"), ("a", "open"), ("b", "x")] if after == ("", "") else []

    async def sweep(org: str, ns: str, min_age: int, *, after: str) -> int:
        swept.append((org, ns))
        return 0

    monkeypatch.setattr(blob_gc.blobs, "namespaces", namespaces)
    monkeypatch.setattr(blob_gc, "sweep_namespace", sweep)
    monkeypatch.setattr(blob_gc.settings, "document_s3_bucket", "")
    ctx = pass_context.begin("document_blob_gc")
    try:
        asyncio.run(blob_gc.run_pass())
    finally:
        pass_context.clear()
    assert swept == [("a", "open")] and ctx.count == 1
    assert reads == [("a", ["held", "open"]), ("b", ["x"])]
