"""code.test_gate's `must_run` at one hop: a test that reaches the change only through a
helper or a longer chain is a lead, the helper users first among the leads."""

from __future__ import annotations

from server.code.domain.index import test_gate as tg
from tests.unit.test_code_test_gate import _node, _touched


def test_only_a_test_that_uses_the_change_itself_says_must_run() -> None:
    """A test that uses a touched definition at one hop says `must_run`; a test that uses
    it through a helper is a lead ahead of a chain of two calls through source code. A
    coverage run or a changed test file makes a row `must_run` whatever its call chains
    are."""
    inp = tg.GateInputs(
        changed_paths=["lib/cache.py"],
        touched=[_touched("s1", "lib/cache.py", "Cache::close")],
        impacted={
            "x": _node("lib.pool::drain", "lib/pool.py", 1, ["s1"]),
            "c": _node("test_drain", "tests/test_pool.py", 2, ["s1"], callees=["x"]),
            "t": _node("test_close", "tests/test_close.py", 1, ["s1"]),
            "h": _node("open_cache", "tests/test_far.py", 1, ["s1"]),
            "u": _node("test_far", "tests/test_far.py", 2, ["s1"], callees=["h"]),
        },
        test_map=[],
    )
    g = tg.build_gate(inp)
    assert [(r["test_path"], r["must_run"]) for r in g.tests] == [
        ("tests/test_close.py", True),
        ("tests/test_far.py", False),
        ("tests/test_pool.py", False),
    ]
    assert g.tests[1]["evidence"] == "test_far reaches the change in 2 hop(s)"
    assert g.must_run_total == 1
    # the brief's run_first lists the one test tied to the change and counts the leads
    out = tg.run_first(g.tests, tests_total=g.tests_total, must_run_total=1, tests_unnamed=0)
    assert [t["test_path"] for t in out["tests"]] == ["tests/test_close.py"]
    assert out["others_left_out"] == 2
    # a coverage run and a changed test file keep their rows `must_run`
    measured = tg.build_gate(
        tg.GateInputs(
            changed_paths=["lib/cache.py", "tests/test_far.py"],
            touched=inp.touched,
            impacted=inp.impacted,
            test_map=[],
            coverage=[{"test_path": "tests/test_pool.py", "roots": ["s1"], "confidence": 0.5}],
        )
    )
    assert [(r["test_path"], r["why"], r["must_run"]) for r in measured.tests] == [
        ("tests/test_far.py", "changed_test", True),
        ("tests/test_pool.py", "coverage", True),
        ("tests/test_close.py", "static_call", True),
    ]
