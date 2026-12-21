"""The extractor's CPU walks never run on the event loop, and only a few run at once.

Live on image 13.1 `collect_call_names`, a Python walk over the whole parse tree, ran on the
loop in `_edge_names` and in `RoundReads.prefetch`, with up to 8 lanes of edge resolution in
threads queueing the loop's own steps behind them for the interpreter lock.
"""

from __future__ import annotations

import asyncio
import contextlib
import threading
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.app.index import ingest_edges
from server.code.app.index.round_reads import RoundReads
from server.settings import settings


def test_off_loop_runs_at_most_the_setting_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app.index import cpu_gate

    monkeypatch.setattr(settings, "code_ingest_cpu_threads", 2)
    lock = threading.Lock()
    live = peak = 0

    def work(i: int) -> int:
        nonlocal live, peak
        with lock:
            live += 1
            peak = max(peak, live)
        threading.Event().wait(0.02)
        with lock:
            live -= 1
        return i

    async def main() -> list[int]:
        return list(await asyncio.gather(*(cpu_gate.off_loop(work, i) for i in range(12))))

    assert asyncio.run(main()) == list(range(12))
    assert peak == 2


def test_off_loop_follows_a_changed_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app.index import cpu_gate

    async def main() -> int:
        monkeypatch.setattr(settings, "code_ingest_cpu_threads", 1)
        first = cpu_gate._gate()
        monkeypatch.setattr(settings, "code_ingest_cpu_threads", 3)
        return 0 if cpu_gate._gate() is first else 1

    assert asyncio.run(main()) == 1


class _NameRepo:
    async def name_candidates(self, org: str, ns: str, names: list[str]) -> dict[str, Any]:
        return {}

    async def name_candidate_views(self, *_: Any) -> tuple[dict[str, Any], dict[str, Any]]:
        return {}, {}

    async def edges_for_symbols(self, *_: Any, **__: Any) -> list[Any]:
        return []


def _where_collect_call_names_runs(monkeypatch: pytest.MonkeyPatch, target: Any) -> list[bool]:
    """Whether each call of `collect_call_names` ran on the loop's own thread."""
    real = target.collect_call_names
    on_loop: list[bool] = []
    loop_thread = threading.get_ident()

    def spy(*a: Any, **k: Any) -> Any:
        on_loop.append(threading.get_ident() == loop_thread)
        return real(*a, **k)

    monkeypatch.setattr(target, "collect_call_names", spy)
    return on_loop


def _parsed() -> Any:
    from server.code.domain.extract.treesitter import parse_cpp

    return parse_cpp("src/a.cpp", b"int f() { return 1; }\nint g() { return f() + h(); }\n")


def test_the_edge_stage_collects_call_names_off_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    on_loop = _where_collect_call_names_runs(monkeypatch, ingest_edges)

    async def main() -> None:
        await ingest_edges._edge_names(_NameRepo(), "o", "n", _parsed(), None)  # type: ignore[arg-type]

    asyncio.run(main())
    assert on_loop == [False]


def test_a_rounds_prefetch_collects_call_names_off_the_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.domain.extract import edges_treesitter

    on_loop = _where_collect_call_names_runs(monkeypatch, edges_treesitter)

    async def main() -> None:
        reads = RoundReads(_NameRepo(), "o", "n")  # type: ignore[arg-type]
        await reads.prefetch({"src/a.cpp": b"int g() { return h(); }\n"})

    asyncio.run(main())
    assert on_loop and not any(on_loop)


def test_a_cancelled_walk_keeps_its_slot_until_the_thread_finishes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.app.index import cpu_gate

    monkeypatch.setattr(settings, "code_ingest_cpu_threads", 1)
    started = threading.Event()
    release = threading.Event()
    second_started = threading.Event()

    def hold() -> int:
        started.set()
        release.wait(2)
        return 1

    def after() -> int:
        second_started.set()
        return 2

    async def main() -> tuple[bool, int]:
        first = asyncio.create_task(cpu_gate.off_loop(hold))
        assert await asyncio.to_thread(started.wait, 2)
        first.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await first
        second = asyncio.create_task(cpu_gate.off_loop(after))
        await asyncio.sleep(0.05)
        ran_early = second_started.is_set()
        release.set()
        assert await asyncio.wait_for(second, 2) == 2
        return ran_early, int(second_started.is_set())

    assert asyncio.run(main()) == (False, 1)


def test_a_closed_loop_is_collectable_after_a_contended_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`asyncio.run` loops die after a contended `off_loop` wait.

    Four separate `asyncio.run` calls, each gathering two concurrent `off_loop` sleeps
    with the limit at 1, so every second caller waits on the gate. After `gc.collect()`
    each closed loop must be gone; a gate kept in a weak-keyed cache whose value holds
    the loop (the semaphore's `_loop`) keeps every loop alive forever.
    """
    import gc
    import weakref

    from server.code.app.index import cpu_gate

    monkeypatch.setattr(settings, "code_ingest_cpu_threads", 1)

    def work() -> int:
        threading.Event().wait(0.01)
        return 1

    async def main() -> asyncio.AbstractEventLoop:
        loop = asyncio.get_running_loop()
        assert sum(await asyncio.gather(*(cpu_gate.off_loop(work) for _ in range(2)))) == 2
        return loop

    refs = [weakref.ref(asyncio.run(main())) for _ in range(4)]
    gc.collect()
    assert [ref() for ref in refs] == [None, None, None, None]


def test_the_bound_is_per_running_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.app.index import cpu_gate

    monkeypatch.setattr(settings, "code_ingest_cpu_threads", 1)
    barrier = threading.Barrier(2, timeout=5.0)

    def work() -> str:
        barrier.wait()
        return "ok"

    async def run() -> str:
        return await cpu_gate.off_loop(work)

    results: list[str | None] = [None, None]

    def thread_main(index: int) -> None:
        try:
            results[index] = asyncio.run(run())
        except threading.BrokenBarrierError:
            results[index] = "timeout"

    threads = [threading.Thread(target=thread_main, args=(i,)) for i in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    assert results == ["ok", "ok"]


class _TableRepo:
    """A repository that answers name candidate reads from a fixed table."""

    def __init__(self, table: dict[str, list[tuple[str, str, str]]]) -> None:
        self.table = table

    async def name_candidates(
        self, org: str, ns: str, names: list[str]
    ) -> dict[str, list[tuple[str, str, str]]]:
        return {n: self.table[n] for n in names if n in self.table}


def test_the_edge_stage_gates_both_name_tables_off_the_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    real = ingest_edges.gate_name_table
    on_loop: list[bool] = []
    seen_sizes: list[int] = []
    loop_thread = threading.get_ident()

    def spy(table: dict[str, list[tuple[str, str, str]]], lang: str) -> Any:
        on_loop.append(threading.get_ident() == loop_thread)
        seen_sizes.append(len(table))
        return real(table, lang)

    monkeypatch.setattr(ingest_edges, "gate_name_table", spy)
    repo: Any = _TableRepo({"f": [("id:f", "m::f", "function")]})

    async def main() -> None:
        await ingest_edges._edge_names(repo, "o", "n", _parsed(), None)

    asyncio.run(main())
    assert on_loop == [False, False]
    assert seen_sizes[0] >= 1


def test_the_go_external_registrations_walk_callee_targets_off_the_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.domain.extract import edges_treesitter, go_grpc

    monkeypatch.setattr(go_grpc, "has_identifier_registration", lambda pf: True)
    on_loop: list[bool] = []
    loop_thread = threading.get_ident()

    def targets(*_: Any) -> dict[str, str]:
        on_loop.append(threading.get_ident() == loop_thread)
        return {}

    monkeypatch.setattr(edges_treesitter, "callee_targets", targets)
    repo: Any = _TableRepo({})
    pf: Any = SimpleNamespace(lang="go", tree=None)

    async def main() -> None:
        await ingest_edges._go_external_registrations(repo, "o", "n", pf, {}, {})

    asyncio.run(main())
    assert on_loop == [False]


def test_callee_returns_walks_both_rounds_through_the_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.code.domain.extract import edges_treesitter

    monkeypatch.setattr(settings, "code_ingest_cpu_threads", 1)
    lock = threading.Lock()
    live = peak = 0
    on_loop: list[bool] = []
    loop_thread = threading.get_ident()

    class Repo:
        async def return_types_for_qualified(
            self, org: str, ns: str, wanted: list[str]
        ) -> dict[str, str]:
            return {q: f"T.{q}" for q in wanted}

    def targets(pf: Any, name_table: Any, lane_context: Any, out: Any = None) -> dict[str, str]:
        nonlocal live, peak
        on_loop.append(threading.get_ident() == loop_thread)
        with lock:
            live += 1
            peak = max(peak, live)
        threading.Event().wait(0.02)
        with lock:
            live -= 1
        return {"a": "q.A"} if out is None else {}

    monkeypatch.setattr(edges_treesitter, "callee_targets", targets)
    pf: Any = SimpleNamespace(lang="python")
    repo: Any = Repo()

    async def one() -> dict[str, str]:
        return await ingest_edges._ts_callee_returns(repo, "o", "n", pf, {})

    async def main() -> dict[str, str]:
        return await one()

    result = asyncio.run(main())
    assert result == {"a": "T.q.A"}
    assert on_loop == [False, False]

    async def many() -> None:
        await asyncio.gather(*(one() for _ in range(5)))

    asyncio.run(many())
    assert peak == 1


def test_the_tla_lane_walk_goes_through_the_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    from server.code.domain.extract import lang_tla

    monkeypatch.setattr(settings, "code_ingest_cpu_threads", 1)
    lock = threading.Lock()
    live = peak = 0
    on_loop: list[bool] = []
    loop_thread = threading.get_ident()

    def local_edges(pf: Any) -> tuple[list[Any], list[Any]]:
        nonlocal live, peak
        on_loop.append(threading.get_ident() == loop_thread)
        with lock:
            live += 1
            peak = max(peak, live)
        threading.Event().wait(0.03)
        with lock:
            live -= 1
        return [], []

    monkeypatch.setattr(lang_tla, "tla_local_edges", local_edges)
    pf: Any = SimpleNamespace(lang="tla")
    repo: Any = _TableRepo({})

    async def one() -> None:
        await ingest_edges._simple_lane_edges(repo, "o", "n", pf)

    async def main() -> None:
        await asyncio.gather(*(one() for _ in range(5)))

    asyncio.run(main())
    assert on_loop and not any(on_loop)
    assert peak == 1


def test_java_heritage_gates_its_name_table_off_the_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("tree_sitter_java")
    from server.code.domain.extract.lang_java import parse_java

    real = ingest_edges.gate_name_table
    on_loop: list[bool] = []
    loop_thread = threading.get_ident()

    def spy(table: dict[str, list[tuple[str, str, str]]], lang: str) -> Any:
        on_loop.append(threading.get_ident() == loop_thread)
        return real(table, lang)

    monkeypatch.setattr(ingest_edges, "gate_name_table", spy)
    pf = parse_java("src/A.java", b"package com.acme.a;\nclass T extends Base {}\n")
    repo: Any = _TableRepo({"Base": [("id:Base", "com.acme.a::Base", "class")]})

    async def main() -> None:
        await ingest_edges._java_heritage_edges(repo, "o", "n", pf)

    asyncio.run(main())
    assert on_loop == [False]


def test_every_extractor_walk_call_in_the_ingest_modules_is_gated() -> None:
    import ast
    from pathlib import Path

    root = Path(ingest_edges.__file__).resolve().parent
    walks = {"callee_targets", "gate_name_table", "tla_local_edges", "collect_call_names"}
    offenders: list[str] = []
    for filename in (
        "ingest_edges.py",
        "ingest.py",
        "ingest_reconcile.py",
        "round_models.py",
        "round_reads.py",
    ):
        path = root / filename
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            if (
                isinstance(func, ast.Attribute)
                and func.attr == "to_thread"
                and isinstance(func.value, ast.Name)
                and func.value.id == "asyncio"
            ):
                if filename == "ingest_edges.py" or any(
                    isinstance(arg, ast.Name) and arg.id in walks for arg in node.args
                ):
                    offenders.append(f"{filename}:{node.lineno}: asyncio.to_thread")
            if isinstance(func, ast.Name) and func.id in walks:
                offenders.append(f"{filename}:{node.lineno}: direct call {func.id}")
    assert offenders == []
