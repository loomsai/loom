"""`chunks.copy_revision` with flags, run on clickhouse-local against the real tables.

A re-flagged copy writes each chunk's hidden-text columns from the flag arrays by
`chunk_idx` and every other column as stored; a chunk the arrays do not name is written
hidden. Its count of what landed holds in one namespace, where the copy's rows sit
beside the rows it copied, as in a move across two.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from server.knowledge.store import chunks
from tests.unit.clickhouse_local import CLICKHOUSE, EMBEDDINGS, KeptCH, ddl

pytestmark = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")

PASSAGE = "a" * 64
COPY = dict(revision=2, upto_version=5, to_version=6, to_revision=2, stamp=(0, 0, 0))


def _chunk(idx: int, **over: Any) -> dict[str, Any]:
    return {
        "org": "o",
        "namespace": "ns",
        "source_uri": "doc://a",
        "chunk_idx": idx,
        "content": f"chunk {idx}",
        "doc_version": 5,
        "chunk_metadata": '{"revision":2}',
        "embedding_model": "m",
        "embedding_dim": 3072,  # the width the table's codec declares
        "embedding": [0.5] * 3072,
        **over,
    }


async def _stored(tmp_path: Path, *rows: dict[str, Any]) -> KeptCH:
    ch = KeptCH(tmp_path, EMBEDDINGS[0], ddl("chunks"), ddl("chunk_supersessions"))
    await ch.insert("loom.chunks", list(rows))
    return ch


async def _copied(ch: KeptCH, namespace: str) -> list[dict[str, Any]]:
    return await ch.query_all(
        "SELECT chunk_idx, content, toString(hidden_reason) AS reason, hidden_passage,"
        " hidden, chunk_metadata FROM loom.chunks WHERE namespace = {ns:String}"
        " AND doc_version = 6 ORDER BY chunk_idx",
        {"ns": namespace},
    )


async def test_a_reflagged_copy_writes_the_flags_by_chunk_and_hides_an_unnamed_one(
    tmp_path: Path,
) -> None:
    ch = await _stored(tmp_path, _chunk(0), _chunk(1), _chunk(2))
    flags = chunks.ChunkFlags(
        idx=(1, 0), reason=("css_hidden", ""), passage=(PASSAGE, ""), hidden=(1, 0)
    )

    landed = await chunks.copy_revision(
        "o",
        "ns",
        "doc://a",
        **COPY,
        to_namespace="ns",
        flags=flags,
        ch=ch,  # type: ignore[arg-type]
    )

    assert landed
    assert [
        (r["chunk_idx"], r["reason"], r["hidden_passage"], r["hidden"])
        for r in await _copied(ch, "ns")
    ] == [
        (0, "", "", 0),
        (1, "css_hidden", PASSAGE, 1),
        (2, "", "", 1),  # not named by the flags: hidden, fail closed
    ]
    assert [r["content"] for r in await _copied(ch, "ns")] == ["chunk 0", "chunk 1", "chunk 2"]
    # the revision's chunks are read back one per index, the copy's being the newest
    served = await chunks.revision_chunks(
        "o",
        "ns",
        "doc://a",
        revision=2,
        upto_version=6,
        content=True,
        ch=ch,  # type: ignore[arg-type]
    )
    assert [(c.chunk_idx, c.hidden, c.content) for c in served] == [
        (0, 0, "chunk 0"),
        (1, 1, "chunk 1"),
        (2, 1, "chunk 2"),
    ]


async def test_the_count_of_what_landed_holds_in_one_namespace_and_across_two(
    tmp_path: Path,
) -> None:
    ch = await _stored(tmp_path, _chunk(0), _chunk(1))
    assert await chunks.copy_revision(
        "o",
        "ns",
        "doc://a",
        **COPY,
        to_namespace="other",
        ch=ch,  # type: ignore[arg-type]
    )
    assert [r["chunk_idx"] for r in await _copied(ch, "other")] == [0, 1]

    # a chunk of another revision is not copied and not counted
    ch = await _stored(tmp_path / "two", _chunk(0), _chunk(1, chunk_metadata='{"revision":1}'))
    flags = chunks.ChunkFlags(idx=(0,), reason=("",), passage=("",), hidden=(0,))
    assert await chunks.copy_revision(
        "o",
        "ns",
        "doc://a",
        **COPY,
        to_namespace="ns",
        flags=flags,
        ch=ch,  # type: ignore[arg-type]
    )
    assert [r["chunk_idx"] for r in await _copied(ch, "ns")] == [0]
