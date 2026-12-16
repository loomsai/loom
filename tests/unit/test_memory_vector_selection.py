"""The selection of the namespaces that get a memory vector index, and the registry of
every index of the deployment.

A defect this fails on: a selection that flaps a namespace between `hnsw` and
`brute_force` around the floor, writes a `method` row while a process below the
migration is live, or a new `IndexSpec` whose graphs the cache check does not count.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from server.core import cell, org_registry
from server.core.schema.vector_index_ddl import INDEX_TABLES
from server.core.vectors.index import domain as vi
from server.core.vectors.index import state as index_state
from server.memory.app import vector_index_build as app
from server.memory.domain.vector_index import INDEX_SPECS, MEMORY_INDEX, Size, select
from server.settings import settings

ROOT = Path(__file__).resolve().parents[2]


def _sizes(*rows: tuple[str, str, int]) -> list[Size]:
    return [Size(org, ns, n, 0, n) for org, ns, n in rows]


def test_select_takes_the_largest_of_each_org_up_to_the_cap() -> None:
    sizes = _sizes(("o1", "a", 900), ("o1", "b", 700), ("o1", "c", 650), ("o2", "d", 600))
    assert select(sizes, indexed=set(), cap=2, min_rows=600) == {
        ("o1", "a"),
        ("o1", "b"),
        ("o2", "d"),
    }


def test_select_needs_the_floor_for_a_new_index() -> None:
    assert select(_sizes(("o", "a", 599)), indexed=set(), cap=5, min_rows=600) == set()


def test_an_indexed_namespace_keeps_its_slot_down_to_half_the_floor() -> None:
    sizes = _sizes(("o", "held", 300), ("o", "big", 5000))
    assert select(sizes, indexed={("o", "held")}, cap=1, min_rows=600) == {("o", "held")}
    shrunk = _sizes(("o", "held", 299), ("o", "big", 5000))
    assert select(shrunk, indexed={("o", "held")}, cap=1, min_rows=600) == {("o", "big")}


def test_a_lowered_cap_drops_the_smallest_indexed_namespaces() -> None:
    sizes = _sizes(("o", "a", 900), ("o", "b", 800), ("o", "c", 700))
    indexed = {("o", "a"), ("o", "b"), ("o", "c")}
    assert select(sizes, indexed=indexed, cap=2, min_rows=600) == {("o", "a"), ("o", "b")}
    assert select(sizes, indexed=indexed, cap=0, min_rows=600) == set()


def test_select_ranks_by_live_rows() -> None:
    """An erased namespace's rows stay as tombstones: it neither takes nor keeps an
    org's slot ahead of a live one."""
    erased = Size("o", "erased", 700_000, 0, 0)
    live = Size("o", "live", 5000, 0, 5000)
    assert select([erased, live], indexed=set(), cap=1, min_rows=600) == {("o", "live")}
    held = {("o", "erased")}
    assert select([erased, live], indexed=held, cap=1, min_rows=600) == {("o", "live")}


class _Writes:
    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, below_live: bool = False) -> None:
        self.calls: list[tuple[Any, ...]] = []
        self.sizes = _sizes(("o", "new", 700), ("o", "kept", 650), ("o", "small", 10))
        self.states = [
            SimpleNamespace(org="o", namespace="kept", method=vi.HNSW),
            SimpleNamespace(org="o", namespace="gone", method=vi.HNSW),
        ]

        async def read_below(_ch: Any, migration: int) -> tuple[int, bool]:
            assert migration == MEMORY_INDEX.migration
            return 0, below_live

        async def sizes(*, min_rows: int) -> list[Size]:
            self.calls.append(("sizes", min_rows))
            return self.sizes

        async def build_states(spec: Any) -> list[Any]:
            return self.states

        def record(name: str) -> Any:
            async def write(spec: Any, org: str, *args: Any, **kwargs: Any) -> None:
                assert spec is MEMORY_INDEX
                self.calls.append((name, org, *args, kwargs.get("detail")))

            return write

        monkeypatch.setattr(app.instances, "read_below", read_below)
        monkeypatch.setattr(app.repo, "sizes", sizes)
        monkeypatch.setattr(app.index_state, "build_states", build_states)
        for name in ("request_reset", "write_method", "write_size"):
            monkeypatch.setattr(app.index_state, name, record(name))
        monkeypatch.setattr(
            app.index_state, "forget", lambda spec, org: self.calls.append(("forget", org))
        )
        monkeypatch.setattr(app, "get_client", lambda: None)
        monkeypatch.setattr(settings, "memory_vector_index_max_namespaces_per_org", 2)
        monkeypatch.setattr(settings, "memory_vector_index_min_rows", 600)


async def test_selection_writes_the_reset_then_the_method_and_each_size(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _Writes(monkeypatch)
    assert await app.select() == {"hnsw": 1, "brute_force": 1, "size": 2}
    assert w.calls == [
        ("sizes", 600),
        ("request_reset", "o", ["new"], vi.RESET_SET, None),
        ("write_method", "o", "new", vi.HNSW, None),
        ("write_method", "o", "gone", vi.BRUTE_FORCE, None),
        ("write_size", "o", "new", '{"rows": 700, "shared_rows": 0}'),
        ("write_size", "o", "kept", '{"rows": 650, "shared_rows": 0}'),
        ("forget", "o"),
    ]


async def test_an_unchanged_choice_writes_no_method_row(monkeypatch: pytest.MonkeyPatch) -> None:
    """A kept namespace's `method` row keeps its age: only its `size` row is new."""
    w = _Writes(monkeypatch)
    w.states = [SimpleNamespace(org="o", namespace=n, method=vi.HNSW) for n in ("new", "kept")]
    assert await app.select() == {"hnsw": 0, "brute_force": 0, "size": 2}
    assert [c[0] for c in w.calls] == ["sizes", "write_size", "write_size"]


async def test_selection_writes_nothing_while_a_process_below_the_migration_is_live(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _Writes(monkeypatch, below_live=True)
    assert await app.select() == {"held": 1}
    assert w.calls == []


async def test_selection_writes_nothing_for_an_org_that_is_not_active(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A suspended org keeps its index and its rows as they are; another org is chosen."""
    w = _Writes(monkeypatch)
    w.sizes = [*w.sizes, *_sizes(("held", "big", 900))]
    w.states = [*w.states, SimpleNamespace(org="held", namespace="old", method=vi.HNSW)]

    async def refused() -> list[str]:
        return ["held"]

    monkeypatch.setattr(app.org_registry, "work_refused", refused)
    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(app.org_registry, "_holds", False)
    assert await app.select() == {"hnsw": 1, "brute_force": 1, "size": 2}
    assert all(call[1] != "held" for call in w.calls[1:])


async def test_selection_writes_nothing_behind_a_shut_cell_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _Writes(monkeypatch)

    async def shut() -> None:
        return None

    monkeypatch.setattr(app.org_registry, "work_refused", shut)
    assert await app.select() == {}
    assert w.calls == []


def _held_registry(monkeypatch: pytest.MonkeyPatch, orgs: dict[str, str]) -> dict[str, str]:
    """A workers child on a cell: `takes_work` reads this live map and the cell gate."""
    monkeypatch.setattr(settings, "cell", "eu-1")
    monkeypatch.setattr(org_registry, "_holds", True)
    monkeypatch.setattr(org_registry, "_orgs", orgs)
    monkeypatch.setattr(cell, "gate_reason", lambda: "")
    return orgs


async def test_a_suspension_during_the_state_read_writes_nothing_for_the_org(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The org's sizes and states are admitted together: its built index is neither
    reset nor dropped when the suspension lands between the two reads."""
    w = _Writes(monkeypatch)
    orgs = _held_registry(monkeypatch, {"o": "active"})

    async def suspend_then_read(_spec: Any) -> list[Any]:
        orgs["o"] = "suspended"
        return w.states

    monkeypatch.setattr(index_state, "build_states", suspend_then_read)
    assert await app.select() == {"hnsw": 0, "brute_force": 0, "size": 0}
    assert w.calls == [("sizes", 600)]


async def test_a_reactivation_during_the_state_read_keeps_the_built_indexes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _Writes(monkeypatch)
    orgs = _held_registry(monkeypatch, {"o": "suspended"})

    async def reactivate_then_read(_spec: Any) -> list[Any]:
        orgs["o"] = "active"
        return w.states

    monkeypatch.setattr(index_state, "build_states", reactivate_then_read)
    assert await app.select() == {"hnsw": 1, "brute_force": 1, "size": 2}
    assert ("write_method", "o", "kept", vi.BRUTE_FORCE, None) not in w.calls


async def test_a_gate_that_shuts_during_the_state_read_writes_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _Writes(monkeypatch)
    _held_registry(monkeypatch, {"o": "active"})

    async def shut_then_read(_spec: Any) -> list[Any]:
        monkeypatch.setattr(cell, "gate_reason", lambda: "stale")
        return w.states

    monkeypatch.setattr(index_state, "build_states", shut_then_read)
    assert await app.select() == {"hnsw": 0, "brute_force": 0, "size": 0}
    assert w.calls == [("sizes", 600)]


async def test_selection_does_not_run_while_the_index_is_turned_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _Writes(monkeypatch)
    monkeypatch.setattr(settings, "memory_vector_index_max_namespaces_per_org", 0)
    monkeypatch.setattr(app, "_selected_at", None)

    async def build_pass(plane: Any) -> dict[str, int]:
        assert plane is app.MEMORY
        return {"built": 0}

    monkeypatch.setattr(app.build, "run_once", build_pass)
    assert await app.run_once() == {"built": 0}
    assert w.calls == []


async def test_selection_runs_once_an_hour(monkeypatch: pytest.MonkeyPatch) -> None:
    w = _Writes(monkeypatch)
    monkeypatch.setattr(app, "_selected_at", None)

    async def build_pass(plane: Any) -> dict[str, int]:
        return {}

    monkeypatch.setattr(app.build, "run_once", build_pass)
    assert (await app.run_once())["selected_hnsw"] == 1
    assert await app.run_once() == {}
    assert [c[0] for c in w.calls].count("sizes") == 1


async def test_a_failed_selection_still_runs_the_build(monkeypatch: pytest.MonkeyPatch) -> None:
    """A count that times out is noted on the pass and tried again an hour after the
    attempt; the indexes chosen before are still built and verified."""
    _Writes(monkeypatch)
    monkeypatch.setattr(app, "_selected_at", None)
    attempts: list[int] = []

    async def sizes(*, min_rows: int) -> list[Size]:
        attempts.append(min_rows)
        raise TimeoutError("the count timed out")

    noted: list[str] = []
    monkeypatch.setattr(app.repo, "sizes", sizes)
    monkeypatch.setattr(app.pass_context, "note_failure", lambda e, what: noted.append(what))
    built: list[Any] = []

    async def build_pass(plane: Any) -> dict[str, int]:
        built.append(plane)
        return {"ready": 1}

    monkeypatch.setattr(app.build, "run_once", build_pass)
    assert await app.run_once() == {"selection_errors": 1, "ready": 1}
    assert await app.run_once() == {"ready": 1}
    assert (attempts, noted, built) == ([600], ["memory vector index selection"], [app.MEMORY] * 2)


def test_every_index_spec_is_registered() -> None:
    """Every `IndexSpec(...)` constructed under server/ is in `INDEX_SPECS`, whose
    graphs the cache check sums, and its table is one the schema declares an index on."""
    built = []
    for path in sorted((ROOT / "server").rglob("*.py")):
        for node in ast.walk(ast.parse(path.read_text())):
            if isinstance(node, ast.Call) and getattr(node.func, "id", "") == "IndexSpec":
                built.append(path.relative_to(ROOT))
    assert len(built) == len(INDEX_SPECS)
    assert tuple(s.index_table.removeprefix("loom.") for s in INDEX_SPECS) == INDEX_TABLES


def test_the_memory_index_migration_is_the_file_that_creates_its_table() -> None:
    (path,) = (ROOT / "schemas/migrations").glob(f"{MEMORY_INDEX.migration:03d}_*.sql")
    text = path.read_text()
    assert re.search(r"CREATE TABLE IF NOT EXISTS loom\.memory_vectors\b", text)
    assert re.search(r"CREATE TABLE IF NOT EXISTS loom\.memory_vector_state\b", text)
