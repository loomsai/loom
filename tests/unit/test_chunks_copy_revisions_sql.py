"""A tag rewrite's batch copy of chunks (`chunks.copy_revisions`) and of their index rows
(`vector_index.copy_revisions_rows`).

The chunk statement picks the stored rows in an inner query by each move's address,
revision and version, and sets `doc_version`, `tags` and `chunk_metadata` from the
parameter arrays in its outer `REPLACE`; a count after each statement says whether every
chunk landed. On clickhouse-local against the real tables, the copy writes each move's
chunks at its new version with its new tags, and the index copy writes one
`loom.chunk_vectors` row per copied chunk at that version.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.knowledge.store import chunks
from server.knowledge.store import vector_index as vector_index_repo
from server.knowledge.store.chunks import MOVED_SQL, RevisionMove
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, KeptCH, ddl

WIDTH = 3072  # the width the tables' codec and index declare
MOVES = [
    RevisionMove("doc://a", revision=2, upto_version=5, to_version=6, tags=["team:a", "x:1"]),
    RevisionMove("doc://b", revision=1, upto_version=3, to_version=4, tags=["team:a"]),
]
_INDEXED = "{%s:Array(%s)}[indexOf({uris:Array(String)}, source_uri)]"

local = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")


def _counted(here: int, there: int) -> RecordingCH:
    return RecordingCH().on("countIf(doc_version != ", [{"here": here, "there": there}])


async def test_the_copy_picks_rows_in_an_inner_query_and_replaces_from_the_arrays() -> None:
    ch = _counted(3, 3)
    assert await chunks.copy_revisions("o", "ns", MOVES, stamp=(30, 90, 7), ch=ch)  # type: ignore[arg-type]
    [copy] = ch.statements("INSERT INTO loom.chunks", kind="execute")
    outer, inner = copy.sql.split(" FROM (", 1)
    assert outer.startswith("INSERT INTO loom.chunks SELECT * REPLACE (")
    # The filter reads stored columns only: an outer WHERE would read the replaced ones.
    assert "WHERE" not in outer
    assert inner.startswith(
        "SELECT * FROM loom.chunks WHERE org = {org:String} AND namespace = {ns:String} AND "
    )
    assert inner.endswith(f"{MOVED_SQL})")
    for replaced in (
        f"{_INDEXED % ('to_vs', 'UInt64')} AS doc_version",
        f"{_INDEXED % ('tags', 'Array(String)')} AS tags",
        f"toString({_INDEXED % ('revs', 'UInt64')}), '}}')) AS chunk_metadata",
        "now() AS created_at",
        "{rd:UInt16} AS retention_days",
        "{ord:UInt16} AS org_retention_days",
        "{wd:UInt16} AS warm_days",
    ):
        assert replaced in outer, replaced
    assert copy.params == {
        "org": "o",
        "ns": "ns",
        "uris": ["doc://a", "doc://b"],
        "vs": [5, 3],
        "revs": [2, 1],
        "to_vs": [6, 4],
        "tags": [["team:a", "x:1"], ["team:a"]],
        "rd": 30,
        "ord": 90,
        "wd": 7,
    }
    [count] = ch.statements("countIf(doc_version != ", kind="query_one")
    assert count.params == copy.params


async def test_a_count_that_differs_in_any_statement_is_a_copy_that_did_not_land() -> None:
    """Moves whose bindings outgrow one field go in several statements, each counted."""
    wide = [
        RevisionMove(
            f"doc://{n}/" + "p" * 40_000, revision=1, upto_version=3, to_version=4, tags=[]
        )
        for n in range(3)
    ]
    ch = _counted(2, 2)
    assert await chunks.copy_revisions("o", "ns", wide, stamp=(0, 0, 0), ch=ch)  # type: ignore[arg-type]
    copies = ch.statements("INSERT INTO loom.chunks", kind="execute")
    assert [c.params["uris"] for c in copies] == [[m.source_uri] for m in wide]
    assert len(ch.statements("countIf(doc_version != ", kind="query_one")) == 3

    short = RecordingCH().on("countIf(doc_version != ", [{"here": 2, "there": 2}], times=2)
    short.on("countIf(doc_version != ", [{"here": 2, "there": 1}])
    assert not await chunks.copy_revisions("o", "ns", wide, stamp=(0, 0, 0), ch=short)  # type: ignore[arg-type]


def _chunk(uri: str, idx: int, *, version: int, revision: int) -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": "ns",
        "source_uri": uri,
        "chunk_idx": idx,
        "content": f"{uri} chunk {idx}",
        "tags": ["source:decks"],
        "doc_version": version,
        "chunk_metadata": f'{{"revision":{revision}}}',
        "embedding_model": "m",
        "embedding_dim": WIDTH,
        "embedding": [0.5] * WIDTH,
    }


@local
async def test_a_batch_copy_writes_each_moves_chunks_and_index_rows_at_its_new_version(
    tmp_path: Path,
) -> None:
    ch = KeptCH(
        tmp_path,
        EMBEDDINGS[0],
        ddl("chunks"),
        ddl("chunk_supersessions"),
        ddl("chunk_vectors"),
    )
    stored = [
        _chunk("doc://a", 0, version=5, revision=2),
        _chunk("doc://a", 1, version=4, revision=2),  # an earlier version of the revision
        _chunk("doc://a", 2, version=5, revision=1),  # another revision: not copied
        _chunk("doc://b", 0, version=3, revision=1),
        _chunk("doc://c", 0, version=3, revision=1),  # not moved
    ]
    await ch.insert("loom.chunks", stored)

    # The index rows go first, as `chunk_writes.copy_revisions` writes them.
    await vector_index_repo.copy_revisions_rows("o", "ns", MOVES, model="m", dim=WIDTH, ch=ch)  # type: ignore[arg-type]
    assert await chunks.copy_revisions("o", "ns", MOVES, stamp=(0, 0, 0), ch=ch)  # type: ignore[arg-type]

    copied = await ch.query_all(
        "SELECT source_uri, chunk_idx, tags, content,"
        " JSONExtractUInt(chunk_metadata, 'revision') AS revision FROM loom.chunks"
        " WHERE (source_uri, doc_version) IN [('doc://a', 6), ('doc://b', 4)]"
        " ORDER BY source_uri, chunk_idx"
    )
    assert [(r["source_uri"], r["chunk_idx"], r["tags"], r["revision"]) for r in copied] == [
        ("doc://a", 0, ["team:a", "x:1"], 2),
        ("doc://a", 1, ["team:a", "x:1"], 2),
        ("doc://b", 0, ["team:a"], 1),
    ]
    assert [r["content"] for r in copied] == [
        "doc://a chunk 0",
        "doc://a chunk 1",
        "doc://b chunk 0",
    ]
    indexed = await ch.query_all(
        "SELECT source_uri, chunk_idx, doc_version, length(embedding) AS width"
        " FROM loom.chunk_vectors ORDER BY source_uri, chunk_idx"
    )
    assert [(r["source_uri"], r["chunk_idx"], r["doc_version"]) for r in indexed] == [
        ("doc://a", 0, 6),
        ("doc://a", 1, 6),
        ("doc://b", 0, 4),
    ]
    assert {r["width"] for r in indexed} == {WIDTH}
