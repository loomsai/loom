"""A staleness read for a round of long paths stays inside one ClickHouse form field.

`scip_stale_paths` binds the asked paths and, per path, a mark under each of the four
tiers: 800 strings for a 200-path round. ClickHouse refuses a bound HTTP form field over
`http_max_field_value_size` (128 KiB by default), and the driver sends every parameter
longer than 4 KiB as such a field, so an unbounded read fails the whole statement — and
what answers it falls open to "every asked path is stale" for every walk of that size.

Measured on the round below, before the split: the path list renders 39,200 bytes and
the mark list 171,000.
"""

from __future__ import annotations

from typing import Any

import pytest
from clickhouse_connect.driver.binding import format_bind_value

from server.code.domain.index.compiler_tiers import TIERS
from server.code.store.index import CodeRepo

# The server's refusal, and the budget the statement is written to: half of it, for the
# driver's quoting and a server configured lower (server/core/ch_params.py).
SERVER_FIELD_LIMIT = 128 * 1024
FIELD_BUDGET = 64 * 1024
ROUND = 200
PATH_BYTES = 192


def _path(i: int, width: int = PATH_BYTES) -> str:
    """A distinct path of exactly `width` bytes."""
    head, tail = f"src/mod{i:04d}/", f"{i:04d}"
    return head + "d" * (width - len(head) - len(tail)) + tail


class _FieldBoundCH:
    """A ClickHouse that refuses a bound parameter past its field limit, as the HTTP
    interface does, and reports which of the paths a statement asked about are fresh."""

    def __init__(self, fresh: set[str]) -> None:
        self.fresh = fresh
        self.reads: list[dict[str, Any]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None
    ) -> list[dict[str, Any]]:
        params = dict(params or {})
        self.reads.append(params)
        for name, value in params.items():
            size = len(format_bind_value(value).encode())
            if size > SERVER_FIELD_LIMIT:
                raise RuntimeError(f"Field value too long: {name} renders {size} bytes")
        asked = {str(p) for p in params.get("paths", [])}
        return [{"path": p} for p in sorted(asked & self.fresh)]


def _fields(ch: _FieldBoundCH) -> list[dict[str, Any]]:
    assert ch.reads, "the read issued no statement"
    return ch.reads


@pytest.mark.asyncio
async def test_a_round_of_long_paths_never_renders_a_field_past_the_bound() -> None:
    paths = [_path(i) for i in range(ROUND)]
    assert len(set(paths)) == ROUND
    assert all(len(p.encode()) == PATH_BYTES for p in paths)
    fresh = set(paths[::7])
    ch = _FieldBoundCH(fresh)

    stale = await CodeRepo(ch).scip_stale_paths("o", "n", paths)  # type: ignore[arg-type]

    assert stale == set(paths) - fresh, "every asked path is answered, fresh or stale"
    seen: set[str] = set()
    for params in _fields(ch):
        for name, value in params.items():
            assert len(format_bind_value(value).encode()) <= FIELD_BUDGET, name
        asked = {str(p) for p in params["paths"]}
        # The two lists are one statement's: a path's mark cannot be bound apart from
        # the path, or this statement reads it fresh.
        assert {str(m) for m in params["marks"]} == {
            f"scip_stale:{t.producer}:{p}" for t in TIERS for p in asked
        }
        seen |= asked
    assert seen == set(paths)
    assert len(ch.reads) > 1, "one field cannot carry the round"


@pytest.mark.asyncio
async def test_a_covered_paths_round_never_renders_a_field_past_the_bound() -> None:
    # 340 bytes a path: the round still fits the server's field, and passes the budget
    # the coverage read is written to only when the list is cut.
    paths = [_path(i, 340) for i in range(ROUND)]
    assert all(len(p.encode()) == 340 for p in paths)
    ch = _FieldBoundCH(set(paths[::5]))

    covered = await CodeRepo(ch).scip_covered_paths("o", "n", paths)  # type: ignore[arg-type]

    assert covered == set(paths[::5])
    seen: set[str] = set()
    for params in _fields(ch):
        for name, value in params.items():
            assert len(format_bind_value(value).encode()) <= FIELD_BUDGET, name
        seen |= {str(p) for p in params["paths"]}
    assert seen == set(paths)


class _MarkWriteCH:
    """A ClickHouse that refuses a bound parameter past its field limit and answers a
    version read with a version past the newest row of the keys it binds."""

    def __init__(self) -> None:
        self.reads: list[dict[str, Any]] = []
        self.inserts: list[list[dict[str, Any]]] = []

    async def query_one(self, sql: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = dict(params or {})
        for name, value in params.items():
            size = len(format_bind_value(value).encode())
            if size > SERVER_FIELD_LIMIT:
                raise RuntimeError(f"Field value too long: {name} renders {size} bytes")
        self.reads.append(params)
        return {"v": 1000 + len(self.reads)}

    async def insert(self, table: str, rows: list[dict[str, Any]], **_: Any) -> None:
        self.inserts.append([dict(row) for row in rows])


@pytest.mark.asyncio
async def test_a_whole_tree_of_marks_is_a_read_and_an_insert_a_group() -> None:
    """A converter bug can skip a whole tree: 2000 marks of 192-byte paths render 400 KB,
    so they go in groups that each fit one field, one version read and one insert a
    group, not one read a key. Every key is written once, at its group's version."""
    values = {f"scip_stale:clang:{_path(i)}": "c" * 40 for i in range(2000)}
    ch = _MarkWriteCH()

    await CodeRepo(ch).set_states("o", "n", values)  # type: ignore[arg-type]

    assert 1 < len(ch.reads) == len(ch.inserts) < len(values) // 100
    for read, rows in zip(ch.reads, ch.inserts, strict=True):
        assert len(format_bind_value(read["keys"]).encode()) <= FIELD_BUDGET
        assert [row["state_key"] for row in rows] == read["keys"]
    versions = [{row["version"] for row in rows} for rows in ch.inserts]
    assert versions == [{1000 + i} for i in range(1, len(ch.reads) + 1)]
    written = {row["state_key"]: row["state_value"] for rows in ch.inserts for row in rows}
    assert written == values
