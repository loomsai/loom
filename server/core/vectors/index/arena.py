"""The bytes a vector index graph takes in ClickHouse's vector index cache once loaded:
the block model of the graph library's allocator.

ClickHouse loads a part's graph whole. The graph keeps its quantized vectors and its
nodes in two arena allocators, and each reserves blocks that double from 8 MiB to
512 MiB as items fill them; an item never spans two blocks. The cache counts what the
vector blocks reserve, what the node blocks reserve less each block's head, a key slot
per vector and a fixed overhead per graph. The bytes a part holds on disk
(`secondary_indices_uncompressed_bytes`) are a serialized form without the blocks'
free room, and no constant factor turns one into the other. The fixed overhead of a
graph depends on its quantization alone: the same at 64, 256 and 1,024 dimensions for
`i8`; `b1`, which the tables declare from 3,072 dimensions, was measured there.

The constants are properties of the engine, not policies. The integration test
`tests/integration/test_vector_budget_builds.py` and `bench/vector_loaded_bytes.py`
compare the model with the cache's growth when a graph loads.

Pure: no I/O.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from types import MappingProxyType
from typing import Final

MiB: Final = 1 << 20
# The allocator's blocks: the reserve the first one doubles, the largest, and the head
# each block keeps.
ARENA_FIRST: Final = 4 * MiB
ARENA_MAX: Final = 512 * MiB
ARENA_HEAD: Final = 16
# A vector's bytes are rounded up to this.
ALIGN: Final = 8
# The key slot of each vector, and the fixed overhead of each graph by its quantization.
PER_VECTOR_BYTES: Final = 8
PER_GRAPH_BYTES: Final[Mapping[str, int]] = MappingProxyType({"b1": 1_736, "i8": 12_488})
# A node's mean bytes by connectivity M: its level-0 links and header, and its share of
# the upper levels. Unlike a vector, a node is not rounded up.
NODE_BYTES: Final[Mapping[int, int]] = MappingProxyType({32: 276})
# A vector's bytes by the index's quantization, from its width.
QUANTIZED_BYTES: Final[Mapping[str, Callable[[int], int]]] = MappingProxyType(
    {"b1": lambda dim: -(-dim // 8), "i8": lambda dim: dim}
)


def _blocks(n: int, item: int) -> tuple[int, int]:
    """The bytes the allocator reserves for `n` items of `item` bytes, and its blocks."""
    cap, reserved, blocks = ARENA_FIRST, 0, 0
    while n > 0:
        cap = min(max(cap, 1 << (item - 1).bit_length()) * 2, ARENA_MAX)
        n -= (cap - ARENA_HEAD - 1) // item
        reserved += cap
        blocks += 1
    return reserved, blocks


def model_bytes(rows: int, dim: int, quantization: str, connections: int) -> int:
    """The loaded bytes of one graph (one part) of `rows` vectors of `dim` dimensions at
    `quantization` and connectivity `connections`. KeyError for a quantization or a
    connectivity the model does not know."""
    vector = -(-QUANTIZED_BYTES[quantization](dim) // ALIGN) * ALIGN
    node = NODE_BYTES[connections]
    if rows <= 0:
        return 0
    vectors, _ = _blocks(rows, vector)
    nodes, node_blocks = _blocks(rows, node)
    overhead = PER_VECTOR_BYTES * rows + PER_GRAPH_BYTES[quantization]
    return vectors + nodes - ARENA_HEAD * node_blocks + overhead
