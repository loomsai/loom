"""The figures beside a namespace's document vector search method
(`server/knowledge/domain/vector_method_reference.py`): the published benchmark row a
status answers, and the estimate of what an index takes.

A defect these fail on: a reference invented for a width the benchmark has no row at, a
width without a row refused, a row of another width or a farther size answered, and an
estimate that leaves out the second copy of the vectors or the graph.
"""

from __future__ import annotations

import pytest

from server.knowledge.domain import vector_method_reference as reference
from server.knowledge.domain import vector_search_option as rules


def _row(chunks: int, dims: int) -> reference.ReferenceRow:
    return reference.ReferenceRow(chunks, dims, 0.97, 1.0, 40.0, 400.0)


def _facts(**over: object) -> rules.Facts:
    eligible = {
        "namespace_is_reserved": False,
        "max_namespaces": 4,
        "min_chunks": 200_000,
        "fleet_ready": True,
        "clickhouse_version": "26.11.2.1",
        "clickhouse_release": (26, 11),
        "chunks_live": 300_000,
        "retention": False,
        "indexed_elsewhere": 0,
        "memory_bytes": 1,
        "other_graph_bytes": 0,
        "cache_bytes": 5 << 30,
    }
    return rules.Facts(**{**eligible, **over})  # type: ignore[arg-type]


def test_a_width_without_a_row_answers_a_null_reference_and_is_still_eligible(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The benchmark has rows at 3,072 dimensions only: a deployment at 1,536 gets no
    reference, and its width is no reason to refuse `hnsw`."""
    monkeypatch.setattr(reference, "REFERENCE_ROWS", (_row(1_000_000, 3072),))

    assert reference.reference(chunks=1_000_000, dims=1536) is None
    assert reference.reference(chunks=1_000_000, dims=3072) == _row(1_000_000, 3072)
    # Eligibility reads no width and no reference: the facts hold neither.
    assert rules.refusal(_facts()) == ""
    assert not {"dims", "reference", "width"} & set(rules.Facts._fields)


def test_the_module_ships_no_reference_row() -> None:
    assert reference.REFERENCE_ROWS == ()
    assert reference.reference(chunks=1_000_000, dims=3072) is None


def test_the_reference_is_the_row_nearest_the_namespace_in_size_at_its_width(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = (_row(250_000, 3072), _row(1_000_000, 3072), _row(5_000_000, 3072), _row(600_000, 1536))
    monkeypatch.setattr(reference, "REFERENCE_ROWS", rows)

    assert reference.reference(chunks=10, dims=3072) == rows[0]
    assert reference.reference(chunks=700_000, dims=3072) == rows[1]
    assert reference.reference(chunks=90_000_000, dims=3072) == rows[2]
    assert reference.reference(chunks=600_000, dims=3072) == rows[0]  # 350,000 from it, not 400,000
    # Two rows as near: the smaller, whose recall was measured on fewer chunks.
    assert reference.reference(chunks=625_000, dims=3072) == rows[0]


def test_the_estimate_counts_the_second_copy_of_the_vectors_and_the_graph() -> None:
    """A million chunks of 3,072 dimensions: 6,144 bytes of column a chunk, and a graph
    of one bit a dimension and its links, which is what ClickHouse loads."""
    cost = reference.estimate(chunks=1_000_000, dims=3072, quantization="b1")

    assert cost.memory_bytes == 1_000_000 * (384 + reference.GRAPH_LINK_BYTES_LOADED)
    assert cost.storage_bytes == 1_000_000 * (6144 + 384 + reference.GRAPH_LINK_BYTES_ON_DISK)
    assert cost.build_seconds == round(1_000_000 / 6000 + 1_000_000 / 770)
    # One byte a dimension at the other quantization.
    wide = reference.estimate(chunks=1_000_000, dims=1024, quantization="i8")
    assert wide.memory_bytes == 1_000_000 * (1024 + reference.GRAPH_LINK_BYTES_LOADED)
    assert reference.estimate(chunks=0, dims=3072, quantization="b1") == (0, 0, 0)


def test_every_quantization_the_index_is_declared_with_has_its_bytes() -> None:
    from server.core.schema import vector_index_ddl

    declared = {q for _, q in vector_index_ddl.QUANTIZATION_BY_WIDTH}
    assert declared == set(reference.GRAPH_BYTES_PER_DIMENSION)
