"""The retired-version purge removes the postings of the versions it deletes, between
their chunks and their retirement rows, so the lexical leg of knowledge.search never
ranks a purged version.

The pass runs on clickhouse-local over the production table definitions, with the
postings the migration's view writes (the harness of tests/unit/test_lexical_postings_rank.py),
and its statement order and bounds through the recording client of
tests/unit/test_retired_purge.py.

A defect these fail on: postings left after their chunks and retirement rows are gone,
which rank a version that has no row; a retirement row deleted while its version's
postings are stored; a stopped pass whose rows no later pass removes; a retirement
delete sent for versions whose term rows stayed; a pass that starts its deletes while
a mutation of the postings is unfinished, that its own unwaited delete ends, or that
stops counting the postings' mutations before it has sent that delete; and a namespace
with no posting that is purged differently or is sent a delete of postings.
"""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

from server.core.datetimes import naive_utc_now
from server.knowledge.app import search
from server.knowledge.store import chunk_terms
from server.knowledge.store import retired_purge as store
from server.knowledge.workers import retired_purge as worker
from tests.unit import clickhouse_local
from tests.unit.clickhouse_local import ddl
from tests.unit.test_lexical_postings_rank import _chunk, _db, _Kept, _q, _retire
from tests.unit.test_retired_purge import NOW, _document, _keys, _Table

needs_clickhouse = pytest.mark.skipif(
    not clickhouse_local.CLICKHOUSE, reason="clickhouse binary not installed"
)

WINDOW_S = 7 * 86400
URI = "guide"
RETIRED, LIVE = 7, 8
# The three statements a stopped pass did not send: the postings' first delete (the
# chunks are gone), their second (the term rows are gone too), the retirement rows'.
AFTER_CHUNKS = "DELETE FROM loom.chunk_terms"
AFTER_TERM_ROWS = "lightweight_deletes_sync = 0"
AFTER_POSTINGS = "DELETE FROM loom.chunk_supersessions"


def _guide(tmp_path: Path, *, postings: bool = True) -> _Kept:
    """An imported document whose version 7 was replaced by version 8, both holding the
    word `deploy`, and the same address and version in a neighbouring namespace. With
    `postings` the view wrote every chunk's; without, the chunks predate the view."""
    chunks = [
        _chunk(URI, "deploy window opens", version=RETIRED),
        _chunk(URI, "deploy window closes", idx=1, version=RETIRED),
        _chunk(URI, "deploy today", version=LIVE),
        _chunk(URI, "deploy window opens", version=RETIRED, ns="other"),
    ]
    ch = _db(tmp_path, **{"after" if postings else "before": chunks})
    ch.create(
        ddl("documents"),
        ddl("discussion_turns"),
        _document("n", URI, source_class="imported"),
        _retire(URI, RETIRED),
    )
    return ch


async def _pass(ch: Any) -> worker.Purged:
    """One pass at a time by which the retirement is past the window."""
    return await worker.purge(ch, now=naive_utc_now() + timedelta(days=8), window_s=WINDOW_S)


async def _ids(ch: _Kept) -> dict[int, int]:
    """The posting id of each version of the document."""
    row = await ch.query_one(
        f"SELECT sipHash64('n', '{URI}', toUInt64({RETIRED})) AS retired, "
        f"sipHash64('n', '{URI}', toUInt64({LIVE})) AS live"
    )
    return {int(row["retired"]): RETIRED, int(row["live"]): LIVE}


async def _held(ch: _Kept) -> dict[str, set[int]]:
    """The versions of the document that each of the three tables holds a row of."""
    ids = await _ids(ch)
    scope = "WHERE org = 'o' AND namespace = 'n'"
    chunks = await ch.query_all(f"SELECT DISTINCT doc_version AS v FROM loom.chunks {scope}")
    postings = await ch.query_all(f"SELECT DISTINCT version_id AS id FROM loom.chunk_terms {scope}")
    retired = await ch.query_all(f"SELECT doc_version AS v FROM loom.chunk_supersessions {scope}")
    return {
        "chunks": {int(r["v"]) for r in chunks},
        "postings": {ids[int(r["id"])] for r in postings},
        "retired": {int(r["v"]) for r in retired},
    }


async def _ranked(ch: _Kept) -> set[int]:
    """The versions the postings ranking returns for the word both versions hold."""
    q = _q(["deploy"])
    _where, common = await search._where(q, ch)
    params = (
        common
        | chunk_terms.token_params(q.tokens)
        | {"idfs": [float(x) for x in q.idfs], "avgdl": float(q.avgdl)}
    )
    rows = await chunk_terms.ranked(ch, params, tokens=len(q.tokens), window=20)
    ids = await _ids(ch)
    return {ids[int(r["version_id"])] for r in rows}


class _Stopped:
    """A client that fails in place of the first statement it is sent that holds `at`."""

    def __init__(self, ch: _Kept, at: str) -> None:
        self._ch, self._at = ch, at

    def __getattr__(self, name: str) -> Any:
        return getattr(self._ch, name)

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
        if self._at in " ".join(sql.split()):
            raise ConnectionError("the statement was not sent")
        await self._ch.execute(sql, params, **kw)


BEFORE = {"chunks": {RETIRED, LIVE}, "postings": {RETIRED, LIVE}, "retired": {RETIRED}}
PURGED = {"chunks": {LIVE}, "postings": {LIVE}, "retired": set()}


@needs_clickhouse
async def test_a_purged_version_leaves_no_posting(tmp_path: Path) -> None:
    """Fails when the pass leaves a posting of the version it deleted, or reaches the
    live version's chunks or postings, or the same address and version in another
    namespace."""
    ch = _guide(tmp_path)
    assert await _held(ch) == BEFORE
    live = await ch.query_all(
        "SELECT namespace, term, version_id, chunk_idx FROM loom.chunk_terms "
        f"WHERE namespace = 'other' OR doc_version = {LIVE} OR version_id IN ("
        f"SELECT version_id FROM loom.chunk_terms WHERE doc_version = {LIVE}) "
        "ORDER BY namespace, term, version_id, chunk_idx"
    )
    result = await _pass(ch)
    assert (result.purged, result.postings_kept, result.swept) == (1, 0, True)
    assert await _held(ch) == PURGED
    kept = await ch.query_all(
        "SELECT namespace, term, version_id, chunk_idx FROM loom.chunk_terms "
        "ORDER BY namespace, term, version_id, chunk_idx"
    )
    # The live version's term rows and chunk row, and the neighbour's: nothing else.
    assert kept == live and len(live) == 3 + 4


@needs_clickhouse
async def test_a_purged_version_is_never_ranked(tmp_path: Path) -> None:
    """Fails when the ranking returns the retired version before the pass, after it, or
    between two of its statements: with the retirement rows deleted before the postings
    the version is ranked from then on, and its ids have no row."""
    ch = _guide(tmp_path)
    assert await _ranked(ch) == {LIVE}
    for at in (AFTER_CHUNKS, AFTER_TERM_ROWS, AFTER_POSTINGS):
        with pytest.raises(ConnectionError):
            await _pass(_Stopped(ch, at))
        assert await _ranked(ch) == {LIVE}, at
    await _pass(ch)
    assert await _ranked(ch) == {LIVE}
    assert await _held(ch) == PURGED


@needs_clickhouse
@pytest.mark.parametrize(
    ("at", "left"),
    [
        (AFTER_CHUNKS, {"chunks": {LIVE}, "postings": {RETIRED, LIVE}, "retired": {RETIRED}}),
        (AFTER_POSTINGS, {"chunks": {LIVE}, "postings": {LIVE}, "retired": {RETIRED}}),
    ],
    ids=["after the chunks", "after the postings"],
)
async def test_a_pass_stopped_between_its_deletes_is_finished_by_the_next(
    tmp_path: Path, at: str, left: dict[str, set[int]]
) -> None:
    """Fails when a pass that stopped after its chunk delete, or after its postings
    delete, leaves rows the next pass does not remove: the retirement row stays until
    the last statement, so the next pass reads the version again."""
    ch = _guide(tmp_path)
    with pytest.raises(ConnectionError):
        await _pass(_Stopped(ch, at))
    assert await _held(ch) == left
    result = await _pass(ch)
    assert (result.read, result.purged, result.postings_kept) == (1, 1, 0)
    assert await _held(ch) == PURGED


def _deletes(table: _Table) -> list[str]:
    """The table each delete statement the client was sent names, in order."""
    return [sql.split()[2] for sql, _ in table.calls if sql.startswith("DELETE FROM")]


async def test_the_statements_are_sent_chunks_then_postings_then_retirement_rows() -> None:
    """Fails when a list's deletes come in another order, when the postings delete
    names another set than the list's versions, or when the retirement rows of a list
    whose term rows stayed are deleted: their versions would be ranked."""
    keys = _keys(3)
    table = _Table(keys)
    result = await worker.purge(table, now=NOW, window_s=WINDOW_S)
    part = ["loom.chunks", "loom.chunk_terms", "loom.chunk_terms", "loom.chunk_supersessions"]
    assert _deletes(table) == part
    [ids] = table.sent("SELECT arrayMap(")
    assert ids == {"ns": "ns", "rows": [(uri, version) for _o, _n, _m, uri, version in keys]}
    scopes = [(p["org"], p["ns"], p["ids"]) for p in table.sent("DELETE FROM loom.chunk_terms")]
    assert scopes == [("o", "ns", [0, 1, 2])] * 2
    assert (result.purged, result.postings_kept, result.deletes) == (3, 0, 1)
    assert table.retired == []

    # Term rows stayed: no second postings delete, no retirement delete, and the walk
    # goes on past the list.
    table = _Table(keys)
    table.term_rows = 4
    result = await worker.purge(table, now=NOW, window_s=WINDOW_S)
    assert _deletes(table) == ["loom.chunks", "loom.chunk_terms"]
    assert result.outcome() == {
        "read": 3,
        "purged": 0,
        "kept": 0,
        "postings_kept": 3,
        "deletes": 1,
        "stopped": "",
        "swept": True,
        "tombstones": 0,  # `run_pass` purges old tombstones, after this walk
        "drafts": 0,  # and expires drafts
        "turn_maps_purged": 0,
    }
    assert table.retired == keys and result.after == keys[-1]
    # A later pass reads the versions again and sends the three deletes.
    table.term_rows = 0
    table.calls.clear()
    result = await worker.purge(table, now=NOW, window_s=WINDOW_S)
    assert _deletes(table) == part and table.retired == []
    assert (result.purged, result.postings_kept) == (3, 0)


class _PostingsMutating(_Table):
    """The recording client, with a mutation of the postings unfinished from the delete
    of them that is not waited for."""

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
        await super().execute(sql, params, **kw)
        if sql.startswith("DELETE FROM loom.chunk_terms") and "sync = 0" in sql:
            self.postings_mutations = 1


async def test_an_unfinished_postings_mutation_ends_the_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a pass sends a delete while a mutation of the postings is unfinished
    (an erasure's, a reclaim's, the fill's or an earlier pass's), or when the last
    postings delete of its own first batch, which is not waited for, ends the pass
    before its next batch."""
    table = _Table(_keys(3))
    table.postings_mutations = 1
    result = await worker.purge(table, now=NOW, window_s=WINDOW_S)
    assert (result.stopped, result.swept, result.after) == ("mutation", False, store.START)
    assert table.sent("DELETE FROM") == []
    [read] = table.sent("FROM system.mutations")
    assert read["tables"] == ["chunks", "chunk_supersessions", "discussion_turns", "chunk_terms"]

    monkeypatch.setattr(worker, "_BATCH", 2)
    table = _PostingsMutating(_keys(5))
    result = await worker.purge(table, now=NOW, window_s=WINDOW_S)
    assert (result.stopped, result.swept, result.purged) == ("", True, 5)
    assert table.retired == []
    reads = [read["tables"] for read in table.sent("FROM system.mutations")]
    # The postings are counted until the pass's first unwaited delete of them.
    assert reads[0] == ["chunks", "chunk_supersessions", "discussion_turns", "chunk_terms"]
    assert reads[1:] == [["chunks", "chunk_supersessions", "discussion_turns"]] * 2
    # A mutation of the chunks still ends a pass at any batch.
    table = _PostingsMutating(_keys(5))
    table.mutations = 1
    result = await worker.purge(table, now=NOW, window_s=WINDOW_S)
    assert result.stopped == "mutation" and table.sent("DELETE FROM") == []


class _MutatedByAnotherPath(_Table):
    """The recording client, with a mutation of the postings that another path starts
    while the pass deletes its first list of versions."""

    async def execute(self, sql: str, params: dict[str, Any] | None = None, **kw: Any) -> None:
        await super().execute(sql, params, **kw)
        if sql.startswith("DELETE FROM loom.chunks"):
            self.postings_mutations = 1


@pytest.mark.parametrize(
    ("postings", "term_rows"),
    [(False, 0), (True, 4)],
    ids=["the namespace holds no posting", "the term rows stayed"],
)
async def test_a_pass_with_no_unwaited_postings_delete_counts_their_mutations(
    monkeypatch: pytest.MonkeyPatch, postings: bool, term_rows: int
) -> None:
    """Fails when a pass stops counting the postings' mutations after a list that sent
    no unwaited delete of postings (its namespace holds none, or its term rows stayed):
    an unfinished one is then another path's, and the pass would send its deletes of
    postings beside it."""
    monkeypatch.setattr(worker, "_BATCH", 2)
    table = _MutatedByAnotherPath(_keys(5))
    table.postings, table.term_rows = postings, term_rows
    result = await worker.purge(table, now=NOW, window_s=WINDOW_S)
    assert (result.stopped, result.read, result.deletes) == ("mutation", 2, 1)
    reads = [read["tables"] for read in table.sent("FROM system.mutations")]
    assert reads == [["chunks", "chunk_supersessions", "discussion_turns", "chunk_terms"]] * 2


async def test_a_namespace_without_postings_is_sent_no_postings_delete() -> None:
    """Fails when a pass sends a delete of postings to a namespace that holds none: each
    is a mutation that visits every part of the postings' table."""
    table = _Table(_keys(3))
    table.postings = False
    result = await worker.purge(table, now=NOW, window_s=WINDOW_S)
    assert _deletes(table) == ["loom.chunks", "loom.chunk_supersessions"]
    [read] = table.sent("FROM loom.chunk_terms")
    assert read == {"org": "o", "namespace": "ns"}
    assert (result.purged, result.postings_kept, table.retired) == (3, 0, [])


@needs_clickhouse
async def test_a_namespace_without_postings_is_purged_as_before(tmp_path: Path) -> None:
    """Fails when a namespace that holds no posting keeps a retired version's chunks or
    its retirement row, or when the pass counts its versions as kept."""
    ch = _guide(tmp_path, postings=False)
    assert await _held(ch) == {"chunks": {RETIRED, LIVE}, "postings": set(), "retired": {RETIRED}}
    result = await _pass(ch)
    assert result.outcome() == {
        "read": 1,
        "purged": 1,
        "kept": 0,
        "postings_kept": 0,
        "deletes": 1,
        "stopped": "",
        "swept": True,
        "tombstones": 0,  # `run_pass` purges old tombstones, after this walk
        "drafts": 0,  # and expires drafts
        "turn_maps_purged": 0,
    }
    assert await _held(ch) == {"chunks": {LIVE}, "postings": set(), "retired": set()}
