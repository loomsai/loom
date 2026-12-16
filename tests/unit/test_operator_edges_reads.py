"""The edge reads the upstream rule takes its edges from (`server.memory.store.operator_edges`):
each reads when the edge was first declared."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any

import pytest

from server.memory.domain.upstream import Edge
from server.memory.store import operator_edges
from tests.unit.ch_fake import RecordingCH

pytestmark = pytest.mark.upstream_edges

# Stored naive, to the microsecond; `created_at` is stored to the second.
DECLARED = datetime(2026, 3, 1, 12, 0, 0, 250)


def _row(**over: Any) -> dict[str, Any]:
    return {
        "from_key": "decisions/db",
        "to_key": "assumption/pg",
        "relation": "depends_on",
        "created_at": DECLARED.replace(microsecond=0),
        "author": "ana",
        "run_id": "-",
        "tombstoned_at": None,
        "declared_at": DECLARED,
    } | over


@pytest.mark.parametrize(
    "read",
    [
        lambda ch: operator_edges.counted_edges("o", "n", ["decisions/db"], ch=ch),
        lambda ch: operator_edges.edges_into("o", "n", ["assumption/pg"], ch=ch),
        lambda ch: operator_edges.counted_edge_window("o", "n", after="", end=None, ch=ch),
    ],
    ids=["counted_edges", "edges_into", "counted_edge_window"],
)
async def test_every_reader_of_as_edge_selects_declared_at(
    read: Callable[[RecordingCH], Awaitable[list[Edge]]],
) -> None:
    # Fails when a statement that feeds `as_edge` leaves the column out: every edge it
    # read would look declared by an older build.
    ch = RecordingCH().on("FROM loom.operator_edges", [_row()])
    (edge,) = await read(ch)
    assert "declared_at" in ch.calls[0].sql.split("FROM", 1)[0]
    assert edge.declared == DECLARED.replace(tzinfo=UTC)


def test_as_edge_reads_a_missing_declaration_as_none() -> None:
    edge = operator_edges.as_edge(_row(declared_at=None))
    assert edge.declared is None
    assert edge.written_at == DECLARED.replace(microsecond=0, tzinfo=UTC)
