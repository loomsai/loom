"""The edge reads the upstream rule and a hypothesis's status take their edges from
(`server.memory.store.operator_edges`): each reads when the edge was first declared and
answers an edge once out of its authors' rows (`collapse`). The paged reads read every
page of a key slice, each from the cursor at the last page's last author row, at most
`EDGE_KEYS` keys a slice, so no status is derived from part of a hypothesis's edges."""

from __future__ import annotations

import asyncio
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
        lambda ch: operator_edges.evidence_into("o", "n", ["assumption/pg"], ch=ch),
    ],
    ids=["counted_edges", "edges_into", "counted_edge_window", "evidence_into"],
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


class _CH:
    """Answers each statement from `pages`, in order, and keeps the parameters sent."""

    def __init__(self, *pages: list[dict[str, Any]]) -> None:
        self.pages = list(pages)
        self.params: list[dict[str, Any]] = []

    async def query_all(self, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        self.params.append(params)
        return self.pages.pop(0) if self.pages else []


def _rows(n: int, start: int = 0) -> list[dict[str, Any]]:
    return [
        {
            "from_key": f"exp:{i:05d}",
            "to_key": "hyp:x",
            "relation": "refutes",
            "created_at": datetime(2026, 12, 14),
            "declared_at": datetime(2026, 12, 14, 9, 30, 0, 123456),
            "author": "agent:a",
            "run_id": "-",
            "tombstoned_at": None,
        }
        for i in range(start, start + n)
    ]


def test_evidence_into_reads_every_page() -> None:
    ch = _CH(_rows(operator_edges.EDGE_PAGE), _rows(3, operator_edges.EDGE_PAGE))
    edges = asyncio.run(operator_edges.evidence_into("o", "n", ["hyp:x"], ch=ch))  # type: ignore[arg-type]
    assert len(edges) == operator_edges.EDGE_PAGE + 3 and len(ch.params) == 2
    first, second = ch.params
    assert (first["af"], first["at"], first["ar"]) == ("", "", "")
    last = f"exp:{operator_edges.EDGE_PAGE - 1:05d}"
    assert (second["af"], second["at"], second["ar"]) == (last, "hyp:x", "refutes")
    assert first["relations"] == ["refutes", "supports", "tests", "validates"]
    # When it was declared, to the microsecond.
    assert edges[0].declared is not None and edges[0].declared.microsecond == 123456


def test_edge_reads_slice_at_edge_keys() -> None:
    ch = _CH()
    keys = [f"hyp:{i:03d}" for i in range(250)]
    assert asyncio.run(operator_edges.evidence_into("o", "n", keys, ch=ch)) == []  # type: ignore[arg-type]
    assert [len(p["keys"]) for p in ch.params] == [100, 100, 50]
    assert [k for p in ch.params for k in p["keys"]] == keys


def test_the_evidence_statement_reads_one_page_past_the_cursor() -> None:
    sql = operator_edges._EVIDENCE_INTO_SQL
    assert "declared_at" in sql and "LIMIT {page:UInt32}" in sql
    assert "ORDER BY from_key, to_key, relation" in sql and "from_key >= {af:String}" in sql


# Each author holds its own row of an edge; every read answers an edge once.

T1, T2 = datetime(2026, 3, 1, 12, 0, 0), datetime(2026, 3, 1, 12, 0, 5)


def _authored(author: str, at: datetime, *, gone: bool = False, **over: Any) -> dict[str, Any]:
    return _row(author=author, created_at=at, tombstoned_at=at if gone else None) | over


def test_two_live_authors_collapse_to_the_newer_row() -> None:
    (row,) = operator_edges.collapse([_authored("ana", T2), _authored("bo", T1)])
    assert (row["author"], row["created_at"]) == ("ana", T2)


def test_a_live_row_outranks_another_authors_newer_tombstone() -> None:
    (row,) = operator_edges.collapse([_authored("ana", T1), _authored("bo", T2, gone=True)])
    assert row["author"] == "ana" and row["tombstoned_at"] is None


def test_an_edge_every_author_removed_collapses_to_the_newest_tombstone() -> None:
    rows = [_authored("ana", T1, gone=True), _authored("bo", T2, gone=True)]
    (row,) = operator_edges.collapse(rows)
    assert row["author"] == "bo" and row["tombstoned_at"] == T2


def test_a_tie_on_the_write_second_keeps_the_greater_author_in_any_order() -> None:
    rows = [_authored("ana", T1), _authored("bo", T1)]
    assert [r["author"] for r in operator_edges.collapse(rows)] == ["bo"]
    assert [r["author"] for r in operator_edges.collapse(rows[::-1])] == ["bo"]


def test_collapse_keeps_each_edge_apart() -> None:
    rows = [_authored("ana", T1), _authored("bo", T1, to_key="assumption/mysql")]
    assert sorted(r["to_key"] for r in operator_edges.collapse(rows)) == [
        "assumption/mysql",
        "assumption/pg",
    ]


async def test_counted_edges_answer_an_edge_another_author_holds_live() -> None:
    # One author removed the edge after the other linked it: still live, once.
    ch = RecordingCH().on(
        "FROM loom.operator_edges", [_authored("ana", T1), _authored("bo", T2, gone=True)]
    )
    (edge,) = await operator_edges.counted_edges("o", "n", ["decisions/db"], ch=ch)
    assert edge.author == "ana" and not edge.tombstoned


def test_a_page_that_ends_inside_an_edges_author_rows_goes_on_with_the_rest(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Three authors of one edge across a page of two: the cursor carries the author, so
    # the third row is read (an edge-only cursor would skip it).
    monkeypatch.setattr(operator_edges, "EDGE_PAGE", 2)
    rows = [{**r, "author": a} for r, a in zip(_rows(1) * 3, ("a", "b", "c"), strict=True)]
    ch = _CH(rows[:2], rows[2:])
    read = asyncio.run(
        operator_edges.author_rows_out("o", "n", ["exp:00000"], relations={"refutes"}, ch=ch)  # type: ignore[arg-type]
    )
    assert [r["author"] for r in read] == ["a", "b", "c"]
    first, second = ch.params
    assert (first["af"], first["at"], first["ar"], first["aa"]) == ("", "", "", "")
    assert (second["af"], second["at"], second["ar"], second["aa"]) == (
        "exp:00000",
        "hyp:x",
        "refutes",
        "b",
    )
    assert "(from_key, to_key, relation, author) >" in operator_edges._EDGE_ROWS_OUT_SQL
    assert "ORDER BY from_key, to_key, relation, author" in operator_edges._EDGE_ROWS_OUT_SQL
    # Each edge once to a caller that reads it as an edge.
    ch = _CH(rows[:2], rows[2:])
    once = asyncio.run(
        operator_edges.edge_rows_out("o", "n", ["exp:00000"], relations={"refutes"}, ch=ch)  # type: ignore[arg-type]
    )
    assert [r["author"] for r in once] == ["c"]
