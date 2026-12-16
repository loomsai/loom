"""The figures shown beside a namespace's document vector search method: the published
benchmark rows, and what an index of a namespace costs.

`REFERENCE_ROWS` holds one row per measured vector width and namespace size: both
methods' recall@10 and p95 for the default search, on synthetic vectors. A width with
no row answers no reference, and the index is still offered there: each build checks
its recall on the namespace's own vectors before a search reads it.

The estimate is per chunk. The index table stores each vector a second time, two bytes
a dimension (`Array(BFloat16)`, uncompressed). The graph holds each vector once more at
the index's quantization, and its links; ClickHouse loads the whole graph to search it.

Only a benchmark change edits this module.

Pure: no I/O.
"""

from __future__ import annotations

from typing import Final, NamedTuple


class ReferenceRow(NamedTuple):
    """One published benchmark row: both methods on one namespace size at one width."""

    chunks: int
    dims: int
    recall_hnsw: float
    recall_brute_force: float
    p95_hnsw_ms: float
    p95_brute_force_ms: float


class Estimate(NamedTuple):
    """What an index of a namespace's live chunks takes."""

    storage_bytes: int
    memory_bytes: int
    build_seconds: int


REFERENCE_ROWS: Final[tuple[ReferenceRow, ...]] = ()

# The index table's column: two bytes a dimension.
COLUMN_BYTES_PER_DIMENSION: Final = 2
# A vector's bytes in the graph, per dimension, by the index's quantization.
GRAPH_BYTES_PER_DIMENSION: Final = {"b1": 1 / 8, "i8": 1.0}
# A chunk's links in the graph beside its quantized vector, as stored and as loaded:
# 197 and 275 bytes at 3,072 dimensions (`b1`), 184 and 275 at 1,024 (`i8`), on 10,000
# synthetic vectors merged into one part.
GRAPH_LINK_BYTES_ON_DISK: Final = 200
GRAPH_LINK_BYTES_LOADED: Final = 275
# The rows a second the fill copies and a merge builds into a graph, on the same
# vectors at 3,072 dimensions. A build's time is an estimate: it grows with the merges
# ClickHouse runs before the parts settle.
FILL_ROWS_PER_SECOND: Final = 6000
GRAPH_ROWS_PER_SECOND: Final = 770


def reference(*, chunks: int, dims: int) -> ReferenceRow | None:
    """The published row at `dims` nearest `chunks` in size, the smaller of two as
    near; None when the benchmark has no row at that width."""
    rows = [row for row in REFERENCE_ROWS if row.dims == dims]
    if not rows:
        return None
    return min(rows, key=lambda row: (abs(row.chunks - chunks), row.chunks))


def estimate(*, chunks: int, dims: int, quantization: str) -> Estimate:
    """What an index of `chunks` vectors of `dims` dimensions takes on disk and in
    ClickHouse's index cache, and how long its build takes."""
    quantized = dims * GRAPH_BYTES_PER_DIMENSION[quantization]
    return Estimate(
        storage_bytes=round(
            chunks * (dims * COLUMN_BYTES_PER_DIMENSION + quantized + GRAPH_LINK_BYTES_ON_DISK)
        ),
        memory_bytes=round(chunks * (quantized + GRAPH_LINK_BYTES_LOADED)),
        build_seconds=round(chunks / FILL_ROWS_PER_SECOND + chunks / GRAPH_ROWS_PER_SECOND),
    )
