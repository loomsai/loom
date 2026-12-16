"""The dead-row bound of the memory index, beside the document index's own.

A defect these fail on: a memory index rebuilt for dead rows below the live ones or
for old dead rows alone (every revision leaves one, so an age bound rebuilds every
namespace that is written to), one kept with more dead rows than live ones or a key
held twice, and a change to the document index's 20% and seven-day bounds.
"""

from __future__ import annotations

from server.core.vectors.index import domain as vi
from server.knowledge.domain import vector_index as docs
from server.memory.app.vector_index_build import MEMORY
from server.memory.domain import vector_index as memory_index


def _state(ready_s: int) -> vi.IndexState:
    return vi.index_state(
        {"org": "o", "namespace": "n", "build": vi.READY, f"{vi.READY_AT}_age_ms": ready_s * 1000}
    )


def _counts(n: int, keys: int, dead: int) -> dict[str, int]:
    return {"n": n, "keys": keys, "dead": dead}


def test_memory_rebuilds_past_as_many_dead_rows_as_live_ones() -> None:
    fresh = _state(60)
    assert not memory_index.worn(_counts(10, 10, 5), fresh)
    assert memory_index.worn(_counts(10, 10, 6), fresh)


def test_memory_rebuilds_for_a_key_held_twice() -> None:
    assert memory_index.worn(_counts(10, 9, 0), _state(60))


def test_memory_keeps_old_dead_rows_under_the_bound() -> None:
    assert not memory_index.worn(_counts(10, 10, 1), _state(30 * 86400))


def test_the_memory_plane_uses_its_own_bound() -> None:
    assert MEMORY.worn is memory_index.worn


def test_the_document_bound_is_unchanged() -> None:
    assert (docs.DEAD_ROWS_SHARE, docs.DEAD_ROWS_SECONDS) == (0.2, 7 * 86400)
    assert docs.worn(_counts(10, 10, 3), _state(60))
    assert not docs.worn(_counts(10, 10, 2), _state(60))
    assert docs.worn(_counts(10, 10, 1), _state(docs.DEAD_ROWS_SECONDS + 1))
