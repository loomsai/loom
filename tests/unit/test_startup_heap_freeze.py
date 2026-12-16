"""Startup freezes its heap (`gc.collect()`, then `gc.freeze()`) before the workers run, so
full collections skip what startup built. The workers child's freeze is in
`test_workers_child.py`."""

from __future__ import annotations

import ast
import gc
import weakref

import pytest

from server import boot
from tests.unit.lifespan_calls import lifespan_calls, lifespan_node


def test_the_freeze_collects_first_so_no_garbage_is_kept() -> None:
    # A full collection moves the interpreter's immortal objects to the permanent
    # generation: the count a freeze adds to.
    gc.collect()
    baseline = gc.get_freeze_count()

    class Node:
        pass

    node = Node()
    node.self = node  # type: ignore[attr-defined]  # a cycle only the collector frees
    gone = weakref.ref(node)
    gc.disable()
    try:
        del node
        boot.freeze_startup_heap()
    finally:
        gc.enable()
    assert gone() is None
    assert gc.get_freeze_count() > baseline


def test_a_failed_embedder_build_does_not_stop_the_boot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.embedding import embedder

    tried: list[str] = []

    def _missing_runtime() -> None:
        tried.append("get_embedder")
        raise ImportError("no fastembed")

    monkeypatch.setattr(embedder, "get_embedder", _missing_runtime)
    boot.build_embedder()
    assert tried == ["get_embedder"]


def test_the_lifespan_freezes_once_its_workers_are_built_and_before_they_run() -> None:
    wanted = [
        "_readiness.run_startup_gates",
        "boot.build_embedder",
        "supervisor.start_all",
        "boot.freeze_startup_heap",
        "boot.start_lease_loop",
        "boot.probe_providers",
    ]
    assert [c for c in lifespan_calls() if c in wanted] == wanted
    # start_all() only creates the workers' tasks, which first run at the lifespan's next
    # suspension point: none may come before the freeze.
    tree = lifespan_node()
    lines = {ast.unparse(n.func): n.lineno for n in ast.walk(tree) if isinstance(n, ast.Call)}
    start, freeze = lines["supervisor.start_all"], lines["boot.freeze_startup_heap"]
    suspensions = [
        n.lineno
        for n in ast.walk(tree)
        if isinstance(n, (ast.Await, ast.AsyncWith, ast.AsyncFor)) and start <= n.lineno <= freeze
    ]
    assert suspensions == []


def test_every_serving_process_freezes_whether_or_not_it_holds_the_lease() -> None:
    # A freeze nested in `if lease.held:` (or any other block) would leave the processes
    # that skip it serving on an unfrozen heap: it is a statement of the lifespan's body.
    assert any(
        isinstance(s, ast.Expr)
        and isinstance(s.value, ast.Call)
        and ast.unparse(s.value.func) == "boot.freeze_startup_heap"
        for s in lifespan_node().body
    )
