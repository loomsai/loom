"""The retired-version purge (`knowledge_retired_purge`): which versions a pass deletes,
in what order, and where it stops.

The rules that live in SQL (which documents may lose their retired versions, what the
deletes of chunks and of retirement rows match) run on clickhouse-local against the
tables as schemas/schema.sql has them. The pass's own bounds run through a client that
keeps the retired versions in a list and records every statement. The postings of the
purged versions are in tests/unit/test_retired_purge_postings.py.

A defect these fail on: a purge of a document a caller wrote, of a version replaced
inside the window, of a deleted document `knowledge.restore` can still bring back, or
of a version whose document has no row; a purge of the version a restore made live
between the pass's two reads; a retirement row deleted while its chunks are
readable; retirement rows a stopped pass left that no later pass removes; a delete
that reaches a version stored under another embedding model; a delete sent while a
mutation of the table is unfinished; more than 16 lists of versions deleted in one
pass; a window under an hour accepted, or a chunk statement sent with the window at 0;
and a pass that starts its walk over instead of at its cursor.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from server.core.past_time import record_bound_ns
from server.knowledge.app import legal_holds
from server.knowledge.domain.live_chunks import live_chunk_sql
from server.knowledge.store import retired_purge as store
from server.knowledge.store.retired_purge import START, Key
from server.knowledge.workers import retired_purge as worker
from server.settings import Settings, settings
from server.settings._live import coerce
from server.workers import pass_context, registry, supervisor
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl, run

NOW = datetime(2030, 1, 1, 12, 0, 0)
WINDOW_S = 7 * 86400
ORG = "o"
M1, M2 = "embed-a", "embed-b"
SETTING = "knowledge_retired_version_purge_seconds"
# A name that alone is too long for the cursor.
WIDE = pass_context.MAX_CURSOR

# A vector of the width the column's codec is declared for.
_VECTOR = "arrayWithConstant(3072, 0.1)"

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="needs the clickhouse binary")


@pytest.fixture(autouse=True, scope="module")
def _no_holds() -> Iterator[None]:
    """No namespace here is under a legal hold; a held one's versions are in
    tests/unit/test_legal_hold_purges.py."""

    async def active(org: str, namespaces: Sequence[str] | None = None) -> set[str]:
        return set()

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(legal_holds, "namespaces_with_active_holds", active)
        yield


def _ago(**delta: float) -> str:
    return (NOW - timedelta(**delta)).strftime("%Y-%m-%d %H:%M:%S")


def _document(
    namespace: str, uri: str, *, source_class: str, deleted: str | None = None, version: int = 9
) -> str:
    stamp = f"'{deleted}'" if deleted else "NULL"
    return (
        "INSERT INTO loom.documents (org, namespace, source_uri, content, tags, version,"
        " superseded_at, source_class) VALUES"
        f" ('{ORG}', '{namespace}', '{uri}', 'text', [], {version}, {stamp}, '{source_class}')"
    )


def _version(
    namespace: str, uri: str, version: int, *, retired: str | None, model: str = M1
) -> list[str]:
    """Two chunk rows of one version, and its retirement row when it is retired."""
    out = [
        "INSERT INTO loom.chunks (org, namespace, source_uri, chunk_idx, content, tags,"
        " embedding_model, doc_version, embedding) VALUES "
        + ", ".join(
            f"('{ORG}', '{namespace}', '{uri}', {i}, 'v{version} c{i}', [], '{model}',"
            f" {version}, {_VECTOR})"
            for i in range(2)
        )
    ]
    if retired:
        out.append(
            "INSERT INTO loom.chunk_supersessions (org, namespace, embedding_model,"
            " source_uri, doc_version, superseded_at) VALUES"
            f" ('{ORG}', '{namespace}', '{model}', '{uri}', {version}, '{retired}')"
        )
    return out


def _database(path: Path, *rows: str) -> KeptCH:
    ch = KeptCH(
        path,
        "SET enable_quantized_codec = 1",
        ddl("chunks"),
        ddl("chunk_supersessions"),
        ddl("chunk_terms"),  # no view fills it: these versions have no postings
        ddl("documents"),
        ddl("discussion_turns"),
    )
    run(list(rows), "SELECT 1", path=path)
    return ch


async def _stored(ch: KeptCH, namespace: str) -> tuple[set[tuple], set[tuple]]:
    """The (model, address, version) keys the namespace's chunk rows and retirement rows
    hold."""
    key = "embedding_model AS m, source_uri AS u, doc_version AS v"
    where = f"WHERE org = '{ORG}' AND namespace = '{namespace}'"
    chunks = await ch.query_all(f"SELECT DISTINCT {key} FROM loom.chunks {where}")
    retired = await ch.query_all(f"SELECT {key} FROM loom.chunk_supersessions FINAL {where}")
    as_keys = lambda rows: {(r["m"], r["u"], int(r["v"])) for r in rows}  # noqa: E731
    return as_keys(chunks), as_keys(retired)


async def _live(ch: KeptCH, namespace: str) -> set[tuple]:
    """The (model, address, version) keys a reader of the namespace's live chunks sees."""
    rows = await ch.query_all(
        "SELECT DISTINCT embedding_model AS m, source_uri AS u, doc_version AS v"
        " FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String}"
        f" AND {live_chunk_sql(namespace='ns')}",
        {"org": ORG, "ns": namespace},
    )
    return {(r["m"], r["u"], int(r["v"])) for r in rows}


# ------------------------------------------------- which versions go (real SQL)


@pytest.fixture(scope="module")
def purged(tmp_path_factory: pytest.TempPathFactory) -> tuple[KeptCH, worker.Purged]:
    """One database with a namespace for each rule, after one pass over it."""
    if CLICKHOUSE is None:
        pytest.skip("needs the clickhouse binary")
    old, live = _ago(days=30), None
    rows = [
        # a caller's document, with a version replaced long ago
        _document("asserted", "doc://a", source_class="asserted"),
        *_version("asserted", "doc://a", 1, retired=old),
        *_version("asserted", "doc://a", 2, retired=live),
        # an imported document: one version replaced inside the window, one before it
        _document("window", "doc://w", source_class="imported"),
        *_version("window", "doc://w", 1, retired=_ago(days=7, seconds=1)),
        *_version("window", "doc://w", 2, retired=_ago(days=7, seconds=-1)),
        *_version("window", "doc://w", 3, retired=live),
        # two deleted imported documents, one inside the time a restore reaches
        _document("deleted", "doc://kept", source_class="imported", deleted=_ago(days=89)),
        *_version("deleted", "doc://kept", 1, retired=_ago(days=200)),
        *_version("deleted", "doc://kept", 2, retired=_ago(days=89)),
        _document("deleted", "doc://gone", source_class="imported", deleted=_ago(days=91)),
        *_version("deleted", "doc://gone", 1, retired=_ago(days=200)),
        *_version("deleted", "doc://gone", 2, retired=_ago(days=91)),
        # retired versions with no document row
        *_version("norow", "doc://n", 1, retired=old),
        # one address and version under two models, retired under one of them
        _document("models", "doc://m", source_class="imported"),
        *_version("models", "doc://m", 1, retired=old, model=M1),
        *_version("models", "doc://m", 1, retired=live, model=M2),
    ]
    ch = _database(tmp_path_factory.mktemp("retired-purge"), *rows)
    result = asyncio.run(worker.purge(ch, now=NOW, window_s=WINDOW_S))
    return ch, result


def test_a_callers_document_is_never_purged(purged: tuple[KeptCH, worker.Purged]) -> None:
    chunks, retired = asyncio.run(_stored(purged[0], "asserted"))
    assert chunks == {(M1, "doc://a", 1), (M1, "doc://a", 2)}
    assert retired == {(M1, "doc://a", 1)}


def test_a_replaced_version_younger_than_the_window_stays(
    purged: tuple[KeptCH, worker.Purged],
) -> None:
    chunks, retired = asyncio.run(_stored(purged[0], "window"))
    # Version 1 was replaced a second before the cutoff and version 2 a second after.
    assert chunks == {(M1, "doc://w", 2), (M1, "doc://w", 3)}
    assert retired == {(M1, "doc://w", 2)}
    assert asyncio.run(_live(purged[0], "window")) == {(M1, "doc://w", 3)}


def test_a_deleted_documents_versions_wait_90_days(purged: tuple[KeptCH, worker.Purged]) -> None:
    chunks, retired = asyncio.run(_stored(purged[0], "deleted"))
    kept = {(M1, "doc://kept", 1), (M1, "doc://kept", 2)}
    # Deleted 89 days ago: a restore still reaches it, so even the version replaced
    # 200 days ago stays. Deleted 91 days ago: every version goes.
    assert chunks == kept
    assert retired == kept


def test_a_missing_document_row_skips_the_version(purged: tuple[KeptCH, worker.Purged]) -> None:
    chunks, retired = asyncio.run(_stored(purged[0], "norow"))
    assert chunks == retired == {(M1, "doc://n", 1)}


def test_the_delete_names_the_embedding_model(purged: tuple[KeptCH, worker.Purged]) -> None:
    chunks, retired = asyncio.run(_stored(purged[0], "models"))
    assert chunks == {(M2, "doc://m", 1)}
    assert retired == set()
    assert asyncio.run(_live(purged[0], "models")) == {(M2, "doc://m", 1)}


def test_the_pass_counts_what_it_read_purged_and_kept(
    purged: tuple[KeptCH, worker.Purged],
) -> None:
    result = purged[1]
    # Read: the eight versions retired before the cutoff. Purged: window 1, gone 1 and
    # 2, models 1. Kept: asserted 1, kept 1 and 2, norow 1. Tombstones: no document
    # derived row is old enough.
    assert result.outcome() == {
        "read": 8,
        "purged": 4,
        "kept": 4,
        "postings_kept": 0,
        "deletes": 3,
        "stopped": "",
        "swept": True,
        "tombstones": 0,
        "drafts": 0,
        "turn_maps_purged": 0,
    }


class _Watched:
    """A client that reads the namespace's live versions after every statement it runs,
    and can fail the delete of the retirement rows."""

    def __init__(self, ch: KeptCH, namespace: str, *, fail_supersessions: bool = False) -> None:
        self._ch, self._namespace, self._fail = ch, namespace, fail_supersessions
        self.live_after: list[set[tuple]] = []
        self.deleted_from: list[str] = []

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ch, name)

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
        table = sql.split()[2]
        if self._fail and table == "loom.chunk_supersessions":
            raise ConnectionError("the statement was not sent")
        await self._ch.execute(sql, params, **kw)
        self.deleted_from.append(table)
        self.live_after.append(await _live(self._ch, self._namespace))


def _replaced_twice(path: Path) -> KeptCH:
    return _database(
        path,
        _document("ns", "doc://d", source_class="imported"),
        *_version("ns", "doc://d", 1, retired=_ago(days=30)),
        *_version("ns", "doc://d", 2, retired=_ago(days=20)),
        *_version("ns", "doc://d", 3, retired=None),
    )


@needs_clickhouse
def test_chunks_are_deleted_before_their_supersession_rows(tmp_path: Path) -> None:
    ch = _Watched(_replaced_twice(tmp_path), "ns")
    asyncio.run(worker.purge(ch, now=NOW, window_s=WINDOW_S))
    # The namespace holds no posting, so none is deleted.
    assert ch.deleted_from == ["loom.chunks", "loom.chunk_supersessions"]
    # After each of the two deletes a reader sees the live version alone: the other
    # order shows versions 1 and 2 as live between them.
    assert ch.live_after == [{(M1, "doc://d", 3)}] * 2
    assert asyncio.run(_stored(ch, "ns")) == ({(M1, "doc://d", 3)}, set())


@needs_clickhouse
def test_a_crash_between_the_two_deletes_is_healed_by_the_next_pass(tmp_path: Path) -> None:
    kept = _replaced_twice(tmp_path)
    with pytest.raises(ConnectionError):
        asyncio.run(
            worker.purge(_Watched(kept, "ns", fail_supersessions=True), now=NOW, window_s=WINDOW_S)
        )
    orphans = {(M1, "doc://d", 1), (M1, "doc://d", 2)}
    assert asyncio.run(_stored(kept, "ns")) == ({(M1, "doc://d", 3)}, orphans)
    assert asyncio.run(_live(kept, "ns")) == {(M1, "doc://d", 3)}
    # The failed pass moved no cursor past them, so the next one reads the rows again.
    result = asyncio.run(worker.purge(kept, now=NOW, window_s=WINDOW_S))
    assert asyncio.run(_stored(kept, "ns")) == ({(M1, "doc://d", 3)}, set())
    assert (result.purged, result.swept) == (2, True)


class _RestoredAfterTheWalk:
    """A client through which a `knowledge.restore` of `uri` lands right after the walk's
    read: the retirement row of the version its delete retired is removed, then the
    document is written live under the stamp of the time the pass runs at."""

    def __init__(self, ch: KeptCH, namespace: str, uri: str) -> None:
        self._ch, self._namespace, self._uri = ch, namespace, uri

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ch, name)

    async def query_all(self, sql: str, params: dict[str, Any] | None = None) -> list[Any]:
        rows = await self._ch.query_all(sql, params)
        if "FROM loom.chunk_supersessions FINAL" in sql and rows:
            where = f"org = '{ORG}' AND namespace = '{self._namespace}'"
            await self._ch.execute(
                f"DELETE FROM loom.chunk_supersessions WHERE {where} AND source_uri = '{self._uri}'"
            )
            await self._ch.execute(
                _document(
                    self._namespace,
                    self._uri,
                    source_class="imported",
                    version=record_bound_ns(NOW),
                )
            )
        return rows


@needs_clickhouse
def test_a_restore_between_the_walk_and_the_document_read_keeps_its_version(
    tmp_path: Path,
) -> None:
    """Fails when the purge judges a version from a document row written after the walk
    read the version as retired: the restore's document is live and imported, and its
    chunks would be deleted."""
    kept = _database(
        tmp_path,
        # Deleted 30 days ago: a restore still reaches it, and the version its delete
        # retired is past the window.
        _document("ns", "doc://d", source_class="imported", deleted=_ago(days=30)),
        *_version("ns", "doc://d", 1, retired=_ago(days=30)),
        # Written a microsecond before the time a pass leaves documents from: judged.
        _document(
            "ns",
            "doc://settled",
            source_class="imported",
            version=record_bound_ns(NOW - worker._UNSETTLED) - 1000,
        ),
        *_version("ns", "doc://settled", 1, retired=_ago(days=30)),
        *_version("ns", "doc://settled", 2, retired=None),
    )
    result = asyncio.run(
        worker.purge(_RestoredAfterTheWalk(kept, "ns", "doc://d"), now=NOW, window_s=WINDOW_S)
    )
    assert (result.read, result.purged, result.kept) == (2, 1, 1)
    live = {(M1, "doc://d", 1), (M1, "doc://settled", 2)}
    assert asyncio.run(_stored(kept, "ns")) == (live, set())
    assert asyncio.run(_live(kept, "ns")) == live


@needs_clickhouse
def test_the_mutation_read_runs_on_the_tables_it_names(tmp_path: Path) -> None:
    assert asyncio.run(store.unfinished_mutations(_replaced_twice(tmp_path))) == 0


# ------------------------------------------------- the pass's bounds (recorded)


class _Table:
    """The retired versions of imported, live documents as a sorted list of keys, changed
    by the purge's statements, each of which it records."""

    def __init__(self, keys: list[Key]) -> None:
        self.retired = sorted(keys)
        # Unfinished mutations of the chunks and the retirement rows, of the turn maps and
        # of the postings, each counted only when the read names its table.
        self.mutations = 0
        self.turn_map_mutations = 0
        self.postings_mutations = 0
        # Whether the namespaces hold postings, and what a count of the term rows left by
        # a delete of them answers.
        self.postings = True
        self.term_rows = 0
        # The turn maps stored by (namespace, source_uri, revision), and the document rows
        # by (namespace, source_uri) as (revision, deleted); (0, False) for one not named.
        self.maps: set[tuple[str, str, int]] = set()
        self.heads: dict[tuple[str, str], tuple[int, bool]] = {}
        self.calls: list[tuple[str, dict[str, Any]]] = []

    def sent(self, needle: str) -> list[dict[str, Any]]:
        return [params for sql, params in self.calls if needle in sql]

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, **_: Any
    ) -> list[dict[str, Any]]:
        params = dict(params or {})
        self.calls.append((sql, params))
        if "FROM loom.chunk_supersessions FINAL" in sql:
            after = [k for k in self.retired if k > tuple(params["after"])]
            names = ("org", "namespace", "embedding_model", "source_uri", "doc_version")
            return [dict(zip(names, k, strict=True)) for k in after[: params["batch"]]]
        if sql.startswith("SELECT DISTINCT org FROM loom.documents"):
            return []  # no org has a document-derived row to purge
        if sql.startswith("SELECT DISTINCT org FROM loom.document_drafts"):
            return []  # no org has a draft to expire
        if "FROM loom.discussion_turns" in sql:
            ns, uris = params["namespace"], set(params["uris"])
            found = [m for m in self.maps if m[0] == ns and m[1] in uris]
            return [{"source_uri": uri, "revision": revision} for _ns, uri, revision in found]
        assert "FROM loom.documents FINAL" in sql  # the documents that may lose versions
        ns, uris = params["namespace"], params["uris"]
        rows = [(uri, *self.heads.get((ns, uri), (0, False))) for uri in uris]
        return [{"source_uri": u, "revision": r, "deleted": d} for u, r, d in rows]

    async def query_one(
        self, sql: str, params: dict[str, Any] | None = None, **_: Any
    ) -> dict[str, Any]:
        params = dict(params or {})
        self.calls.append((sql, params))
        if "FROM loom.chunk_terms" in sql and "LIMIT 1" in sql:
            return {"n": int(self.postings)}
        if "FROM loom.chunk_terms" in sql:
            return {"term_rows": self.term_rows}
        if "FROM system.mutations" in sql:
            named = params["tables"]
            maps = self.turn_map_mutations if "discussion_turns" in named else 0
            postings = self.postings_mutations if "chunk_terms" in named else 0
            return {"n": self.mutations + maps + postings}
        assert sql.startswith("SELECT arrayMap(")  # the versions' ids, read from no table
        return {"ids": list(range(len(params["rows"])))}

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **_: Any) -> None:
        params = dict(params or {})
        self.calls.append((sql, params))
        if sql.startswith("DELETE FROM loom.chunk_supersessions"):
            gone = {(params["org"], params["namespace"], *row) for row in params["rows"]}
            self.retired = [k for k in self.retired if k not in gone]
        if sql.startswith("DELETE FROM loom.discussion_turns"):
            self.maps -= {(params["namespace"], uri, revision) for uri, revision in params["pairs"]}


def _keys(n: int, *, namespace: str = "ns", width: int = 0) -> list[Key]:
    """`n` retired versions of one namespace; `width` pads each address."""
    return [(ORG, namespace, M1, f"doc://{i:04d}".ljust(width, "x"), 1) for i in range(n)]


def test_an_unfinished_mutation_ends_the_pass() -> None:
    table = _Table(_keys(3))
    table.mutations = 1
    result = asyncio.run(worker.purge(table, now=NOW, window_s=WINDOW_S))
    assert (result.stopped, result.swept, result.after) == ("mutation", False, START)
    assert table.sent("DELETE FROM") == []
    assert table.sent("FROM loom.documents") == []
    # Once the mutation is done the same rows are read and deleted.
    table.mutations = 0
    result = asyncio.run(worker.purge(table, now=NOW, window_s=WINDOW_S, after=result.after))
    assert (result.purged, result.swept, table.retired) == (3, True, [])


def test_an_unfinished_turn_map_delete_ends_the_pass() -> None:
    table = _Table(_keys(3))
    table.turn_map_mutations = 1
    result = asyncio.run(worker.purge(table, now=NOW, window_s=WINDOW_S))
    assert (result.stopped, result.swept, result.after) == ("mutation", False, START)
    assert table.sent("DELETE FROM") == []
    (read,) = table.sent("FROM system.mutations")
    assert "discussion_turns" in read["tables"]


def test_a_pass_deletes_at_most_16_lists_of_versions() -> None:
    # Addresses of 6 KiB: one bound parameter of 64 KiB carries ten versions, so the
    # 200 versions of two namespaces are 20 lists of versions.
    keys = _keys(100, namespace="a", width=6 * 1024) + _keys(100, namespace="b", width=6 * 1024)
    table = _Table(keys)
    result = asyncio.run(worker.purge(table, now=NOW, window_s=WINDOW_S))
    assert len(table.sent("DELETE FROM loom.chunks ")) == worker.MAX_DELETES == 16
    assert len(table.sent("DELETE FROM loom.chunk_supersessions ")) == 16
    assert len(table.sent("DELETE FROM loom.chunk_terms ")) == 2 * worker.MAX_DELETES
    assert (result.stopped, result.swept, result.deletes) == ("deletes", False, 16)
    # The cursor is the last version deleted: the next pass deletes the rest and no
    # statement names a version twice.
    assert result.after == max(k for k in keys if k not in table.retired)
    assert len(table.retired) == 200 - result.purged
    result = asyncio.run(worker.purge(table, now=NOW, window_s=WINDOW_S, after=result.after))
    assert (result.stopped, result.swept, table.retired) == ("", True, [])
    sent = table.sent("DELETE FROM loom.chunks ")
    deleted = [(p["namespace"], *row) for p in sent for row in p["rows"]]
    assert len(sent) == 20
    assert len(deleted) == len(set(deleted)) == 200


def test_turn_maps_of_revisions_a_document_no_longer_serves_go_before_its_chunks() -> None:
    table = _Table(_keys(3))
    table.maps = {
        ("ns", "doc://0000", 1),
        ("ns", "doc://0000", 2),
        ("ns", "doc://0000", 3),  # newer than the row a lagging read saw: kept
        ("ns", "doc://0001", 4),
        ("ns", "doc://0001", 5),
        ("ns", "doc://0001", 6),  # written again after the delete a lagging read saw: kept
    }
    table.heads = {("ns", "doc://0000"): (2, False), ("ns", "doc://0001"): (5, True)}
    result = asyncio.run(worker.purge(table, now=NOW, window_s=WINDOW_S))
    assert table.maps == {("ns", "doc://0000", 2), ("ns", "doc://0000", 3), ("ns", "doc://0001", 6)}
    assert (result.turn_maps_purged, result.outcome()["turn_maps_purged"]) == (3, 3)
    statements = [sql.split()[2] for sql, _ in table.calls if sql.startswith("DELETE FROM")]
    assert statements[0] == "loom.discussion_turns" and "loom.chunks" in statements
    assert result.deletes == 2  # one list of maps, one of versions
    # Judged on the row that made each document purgeable: no second read of a head, which
    # could see a delete since (still restorable) or a lagging one.
    assert len(table.sent("FROM loom.documents FINAL")) == 1


def test_no_turn_map_costs_no_delete() -> None:
    table = _Table(_keys(2))
    asyncio.run(worker.purge(table, now=NOW, window_s=WINDOW_S))
    assert table.sent("DELETE FROM loom.discussion_turns") == []


def test_many_turn_maps_take_several_lists_each_counted(monkeypatch: pytest.MonkeyPatch) -> None:
    # Addresses of 6 KiB: one bound parameter of 64 KiB carries ten of them.
    keys = _keys(40, width=6 * 1024)
    table = _Table(keys)
    table.maps = {("ns", k[3], 1) for k in keys}
    table.heads = {("ns", k[3]): (2, False) for k in keys}
    monkeypatch.setattr(worker, "MAX_DELETES", 2)
    result = asyncio.run(worker.purge(table, now=NOW, window_s=WINDOW_S))
    assert (result.stopped, result.deletes) == ("deletes", 2)
    assert table.sent("DELETE FROM loom.chunks ") == []
    assert result.after == START and len(table.retired) == 40
    for sql, params in table.calls:
        if sql.startswith("DELETE FROM loom.discussion_turns"):
            assert sum(len(uri) for uri, _ in params["pairs"]) < 64 * 1024
    # The next pass deletes the rest of the maps, then the versions.
    monkeypatch.setattr(worker, "MAX_DELETES", 16)
    result = asyncio.run(worker.purge(table, now=NOW, window_s=WINDOW_S, after=result.after))
    assert (table.maps, table.retired, result.stopped) == (set(), [], "")


def test_the_pass_ends_at_its_time_budget() -> None:
    table = _Table(_keys(3))
    result = asyncio.run(worker.purge(table, now=NOW, window_s=WINDOW_S, seconds=0))
    assert (result.stopped, result.swept, table.calls) == ("budget", False, [])


def test_no_retired_version_past_the_window_costs_one_read() -> None:
    table = _Table([])
    result = asyncio.run(worker.purge(table, now=NOW, window_s=WINDOW_S))
    assert result.swept and result.outcome()["read"] == 0
    assert [sql.split()[-1] for sql, _ in table.calls] == ["{batch:UInt32}"]
    cutoff = table.calls[0][1]["cutoff"]
    assert cutoff == NOW - timedelta(seconds=WINDOW_S)


def test_zero_keeps_forever_and_under_an_hour_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert Settings.model_fields[SETTING].default == 604_800
    assert [coerce(Settings, SETTING, v) for v in (0, 3600, 86400)] == [0, 3600, 86400]
    for refused in (1, 3599, -1):
        with pytest.raises(ValidationError):
            coerce(Settings, SETTING, refused)
    # At 0 the pass sends no statement on the chunk tables and leaves the walk at its
    # start.
    table = _Table(_keys(3))
    monkeypatch.setattr(settings, SETTING, 0)
    ctx = pass_context.begin(worker.WORKER, resume_cursor=worker.cursor_text(_keys(3)[1]))
    try:
        outcome = asyncio.run(_supervised(table))
    finally:
        pass_context.clear()
    assert table.sent("chunk") == []
    assert outcome["purged"] == 0 and outcome["swept"] is True
    assert worker.parse_cursor(ctx.cursor) == START


async def _supervised(table: _Table) -> dict[str, Any]:
    return await worker.run_pass(table)


def test_the_pass_resumes_from_its_cursor(monkeypatch: pytest.MonkeyPatch) -> None:
    keys = _keys(5)
    table = _Table(keys)
    monkeypatch.setattr(settings, SETTING, 3600)
    monkeypatch.setattr(worker, "_BATCH", 2)
    # A pass whose walk was cut after its first batch leaves that batch's last key.
    monkeypatch.setattr(worker, "MAX_DELETES", 1)
    first = pass_context.begin(worker.WORKER)
    try:
        asyncio.run(_supervised(table))
    finally:
        pass_context.clear()
    assert worker.parse_cursor(first.cursor) == keys[1]
    assert table.retired == keys[2:]
    # The next pass reads from that key, not from the start, and clears the cursor
    # once the walk is done.
    monkeypatch.setattr(worker, "MAX_DELETES", 16)
    table.calls.clear()
    second = pass_context.begin(worker.WORKER, resume_cursor=first.cursor)
    try:
        asyncio.run(_supervised(table))
    finally:
        pass_context.clear()
    walk = table.sent("FROM loom.chunk_supersessions FINAL")
    assert tuple(walk[0]["after"]) == keys[1]
    assert table.retired == []
    assert worker.parse_cursor(second.cursor) == START


@pytest.mark.parametrize(
    ("max_deletes", "seconds", "mutations", "stopped", "wait"),
    [
        (1, 3600.0, 0, "deletes", 300.0),
        (16, 0.0, 0, "budget", 300.0),
        (16, 3600.0, 0, "", 3600.0),
        (16, 3600.0, 1, "mutation", 3600.0),
    ],
    ids=[
        "out of delete statements",
        "out of time",
        "the walk is done",
        "another writer's mutation",
    ],
)
def test_a_pass_that_left_versions_is_followed_by_the_next_one_soon(
    monkeypatch: pytest.MonkeyPatch,
    max_deletes: int,
    seconds: float,
    mutations: int,
    stopped: str,
    wait: float,
) -> None:
    """Fails when a pass that stopped at a bound of its own waits the hourly interval,
    so a backlog leaves at 16 lists of versions an hour, or when a pass that reached the
    end of the walk, or one another writer's unfinished mutation ended, asks for the
    next one early."""
    table = _Table(_keys(5))
    table.mutations = mutations
    monkeypatch.setattr(settings, SETTING, 3600)
    monkeypatch.setattr(worker, "_BATCH", 2)
    monkeypatch.setattr(worker, "MAX_DELETES", max_deletes)
    monkeypatch.setattr(registry, "pass_deadline_seconds", lambda name: seconds)
    ctx = pass_context.begin(worker.WORKER)
    try:
        outcome = asyncio.run(_supervised(table))
    finally:
        pass_context.clear()
    assert outcome["stopped"] == stopped
    spec = registry.worker_spec(worker.WORKER)
    assert settings.knowledge_retired_purge_behind_interval_seconds == 300
    assert supervisor.next_interval_seconds(spec, ctx) == wait


def test_a_cursor_holds_any_key_or_a_point_before_it() -> None:
    key: Key = (ORG, "ns", M1, 'doc://"quoted"/é', 7)
    assert worker.parse_cursor(worker.cursor_text(key)) == key
    # An address longer than the cursor column keeps its start and no version: a key
    # that sorts before the one it stands for, so the walk reads again and skips none.
    long_key: Key = (ORG, "ns", M1, "doc://" + "é" * WIDE, 7)
    text = worker.cursor_text(long_key)
    assert len(text) <= pass_context.MAX_CURSOR
    resumed = worker.parse_cursor(text)
    assert resumed[:3] == long_key[:3] and resumed < long_key
    assert long_key[3].startswith(resumed[3]) and resumed[4] == 0
    for unreadable in ("", "[]", "not json", '["o"]', '["o", "n", "m", "u", "x"]'):
        assert worker.parse_cursor(unreadable) == START


@pytest.mark.parametrize(
    "key",
    [
        ("o" * WIDE, "ns", M1, "doc://a", 7),
        ("org", "n" * 128, "m" * WIDE, "doc://a", 7),
        ("org", "n" * 128, '"' * WIDE, "", 7),
        ('\\"' * WIDE, "n" * 128, "m" * WIDE, "doc://" + "é" * WIDE, 7),
    ],
    ids=["org", "model", "quotes", "every column"],
)
def test_a_name_longer_than_the_cursor_column_resumes_before_its_key(key: Key) -> None:
    """A cursor cut by the store would not parse, and the next pass would walk from the
    start of the table: the key is cut instead, column by column from its right."""
    text = worker.cursor_text(key)
    assert len(text) <= pass_context.MAX_CURSOR
    resumed = worker.parse_cursor(text)
    assert resumed != START and resumed < key
    assert all(whole.startswith(cut) for whole, cut in zip(key[:4], resumed[:4], strict=True))
    # What a pass leaves is what the next one reads.
    ctx = pass_context.begin(worker.WORKER)
    try:
        pass_context.set_cursor(text)
        assert worker.parse_cursor(ctx.cursor) == resumed
    finally:
        pass_context.clear()


def test_the_worker_is_always_registered_and_hourly() -> None:
    spec = registry.worker_spec(worker.WORKER)
    assert spec.interval_seconds == 3600
    row = next(w for w in registry._WORKERS if w.name == worker.WORKER)
    assert row.enabled is None and row.runs_under is None
    assert worker.WORKER in registry.ORG_FREE_WORKERS


# ------------------------------------------------- the expiry of old drafts


class _HeldCursor:
    """The drafts leg's cursor, kept in memory."""

    def __init__(self) -> None:
        self.value: dict[str, Any] = {}

    async def read(self) -> dict[str, Any]:
        return self.value

    async def write(self, value: dict[str, Any]) -> None:
        self.value = value

    async def clear(self) -> None:
        self.value = {}


async def test_the_draft_expiry_goes_on_from_the_org_after_the_last_one_finished(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A pass cut at its deadline leaves the last org it finished as its cursor; the next
    starts after it, and one that finishes the last org has the next start over, so no
    org's old drafts wait for good behind the orgs before it."""
    cursor = _HeldCursor()
    expired: list[str] = []

    async def orgs(*, ch: Any = None) -> list[str]:
        return ["a", "b", "c"]

    async def expire(org: str, *, now: datetime, ch: Any = None) -> int:
        expired.append(org)
        await asyncio.sleep(0.02)  # past the first pass's deadline
        return 1

    monkeypatch.setattr(worker, "_DRAFTS_CURSOR", cursor)
    monkeypatch.setattr(worker.drafts_store, "orgs", orgs)
    monkeypatch.setattr(worker.drafts, "expire", expire)
    cut = await worker.expire_drafts(object(), now=NOW, until=time.monotonic() + 0.01)
    assert (cut, expired, cursor.value) == (1, ["a"], {"after": "a"})
    rest = await worker.expire_drafts(object(), now=NOW, until=time.monotonic() + 60)
    assert (rest, expired, cursor.value) == (2, ["a", "b", "c"], {})
    await worker.expire_drafts(object(), now=NOW, until=time.monotonic() + 0.01)
    assert expired[-1] == "a"
