"""code.test_gate — the pre-PR obligation list: pure assembly rules and the
handler over a fake graph (no ClickHouse)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any
from unittest.mock import patch

import pytest

from server.code.domain.index import test_gate as tg
from server.code.store.index.symbol_rank import _prefer_scip
from server.core.errors import ValidationError
from server.settings import settings

# ---- pure helpers --------------------------------------------------------------


@pytest.mark.parametrize(
    "path, expected",
    [
        ("tests/queries/0_stateless/02345_foo.sql", True),
        ("tests/integration/test_merge/test.py", True),
        ("src/Storages/MergeTree/tests/gtest_parts.cpp", True),
        ("server/memory/app/test_foo.py", True),
        ("pkg/store_test.go", True),
        ("web/app.spec.ts", True),
        ("core/FolioSpec.scala", True),
        ("billing/src/it/scala/LedgerSuite.scala", True),
        ("core/Folio.scala", False),
        ("src/Storages/MergeTree/MergeTreeData.cpp", False),
        ("server/code/app/symbol/symbol.py", False),
        ("docs/testing.md", False),
        ("", False),
    ],
)
def test_is_test_path(path, expected) -> None:
    assert tg.is_test_path(path) is expected


@pytest.mark.parametrize(
    "path, run, unknown",
    [
        (
            "tests/queries/0_stateless/02345_foo_bar.sql",
            "tests/clickhouse-test 02345_foo_bar",
            False,
        ),
        ("tests/queries/0_stateless/02345_foo.sh", "tests/clickhouse-test 02345_foo", False),
        (
            "tests/integration/test_merge_tree/test.py",
            "pytest tests/integration/test_merge_tree",
            False,
        ),
        ("tests/integration/test_x/configs/a.xml", "pytest tests/integration/test_x", False),
        ("tests/unit/test_memory_ask.py", "pytest tests/unit/test_memory_ask.py", False),
        ("pkg/store/store_test.go", "go test ./pkg/store/", False),
        ("web/app.spec.ts", "npx vitest run web/app.spec.ts", False),
        ("src/Storages/MergeTree/tests/gtest_parts.cpp", "", True),
        ("tests/fixtures/data.json", "", True),
    ],
)
def test_run_recipes(path, run, unknown) -> None:
    assert tg.run_command_for(path) == (run, unknown)


def test_run_overrides_win_and_bad_json_is_ignored() -> None:
    ov = '[{"pattern": "gtest_[^/]+\\\\.cpp$", "run": "unit_tests_dbms --gtest_filter={name}*"}]'
    assert tg.run_command_for("src/x/tests/gtest_parts.cpp", ov) == (
        "unit_tests_dbms --gtest_filter=gtest_parts*",
        False,
    )
    assert tg.run_command_for("tests/unit/test_a.py", "not json") == (
        "pytest tests/unit/test_a.py",
        False,
    )
    assert tg.run_command_for("tests/unit/test_a.py", '[{"pattern": "("}]') == (
        "pytest tests/unit/test_a.py",
        False,
    )


def test_stem_partners_follow_the_worker_rule() -> None:
    srcs = ["src/Storages/MergeTree/MergeTreeData.cpp", "src/IO/io.cpp", "server/foo.py"]
    assert tg.stem_partners("src/Storages/MergeTree/tests/gtest_merge_tree_data.cpp", srcs) == []
    assert tg.stem_partners("src/Storages/tests/gtest_mergetreedata.cpp", srcs) == [srcs[0]]
    assert tg.stem_partners("tests/unit/test_foo.py", srcs) == ["server/foo.py"]
    # short stems never match: "io" is inside everything
    assert tg.stem_partners("tests/unit/test_io.py", srcs) == []


def _touched(sid: str, path: str, name: str = "f") -> dict[str, Any]:
    return {"symbol_id": sid, "qualified_name": name, "path": path, "start_line": 1}


def _node(
    name: str, path: str, hop: int, roots: list[str], *, direct: bool | None = None, **extra: Any
) -> dict[str, Any]:
    """A node of the walk. At one hop it is `direct` unless told otherwise, as a test that
    calls a touched definition is."""
    node = {"qualified_name": name, "path": path, "hop": hop, "roots": roots, **extra}
    direct = hop == 1 if direct is None else direct
    if direct:
        node["direct"] = True
    return node


def test_build_gate_orders_by_evidence_and_dedupes() -> None:
    inp = tg.GateInputs(
        changed_paths=["src/alpha.py", "tests/unit/test_zeta.py", "src/b.py"],
        touched=[_touched("s1", "src/alpha.py", "alpha"), _touched("s2", "src/b.py", "b")],
        impacted={
            "t1": _node("test_b_hop", "tests/unit/test_hop.py", 2, ["s2"]),
            "t2": _node("test_m", "tests/unit/test_mapped.py", 1, ["s1"]),
            "c1": _node("caller", "src/c.py", 1, ["s1"]),
        },
        test_map=[
            {"test_path": "tests/unit/test_mapped.py", "src_path": "src/b.py", "confidence": 0.4},
            {
                "test_path": "tests/unit/test_alpha.py",
                "src_path": "src/alpha.py",
                "confidence": 0.7,
            },
            {"test_path": "tests/unit/test_zeta.py", "src_path": "src/alpha.py", "confidence": 0.9},
        ],
        neighbors=[
            {"path": "tests/unit/test_near.py", "callees": 3},
            {"path": "tests/unit/test_hop.py", "callees": 9},
        ],
        measured={"s1": {"executed": True, "commit": "c1"}},
        coverage=[{"test_path": "tests/unit/test_ran.py", "roots": ["s1"], "confidence": 0.5}],
    )
    g = tg.build_gate(inp)
    # Five rows are about the change, so no file neighbour is listed.
    assert [(r["test_path"], r["why"]) for r in g.tests] == [
        ("tests/unit/test_zeta.py", "changed_test"),
        ("tests/unit/test_ran.py", "coverage"),
        ("tests/unit/test_mapped.py", "static_call"),
        ("tests/unit/test_hop.py", "static_call"),
        ("tests/unit/test_alpha.py", "stem_partner"),
    ]
    # A test file keeps its first (strongest) evidence: the changed test is also in the
    # map, and a test a call chain links names its definition, whatever the map says of it.
    assert g.tests[0]["evidence"] == "in the diff"
    assert g.tests[1]["links_to"] == ["alpha"] and g.tests[1]["confidence"] == 0.5
    assert g.tests[1]["evidence"] == "a coverage run measured it executing alpha"
    assert "hop" not in g.tests[1]
    assert g.tests[2]["links_to"] == ["alpha"] and "src_path" not in g.tests[2]
    hop = g.tests[3]
    assert hop["hop"] == 2 and hop["evidence"] == "test_b_hop reaches the change in 2 hop(s)"
    assert hop["links_to"] == ["b"] and hop["callers"] == 1 and "confidence" not in hop
    assert hop["run"] == "pytest tests/unit/test_hop.py" and hop["run_unknown"] is False
    assert g.tests[4]["src_path"] == "src/alpha.py" and "confidence" not in g.tests[4]
    assert g.tests_total == 5 and g.untested == [] and g.unlinked == []
    assert g.obligations is True


def test_each_row_says_whether_its_test_is_tied_to_the_change_or_to_its_file() -> None:
    """A changed test, a measured one, a direct one-hop use and the file named after the
    module are the tests to run, and come first; a longer chain, a stem partner and every
    test-map row (a co-change, a name, a run alone) are not."""
    inp = tg.GateInputs(
        changed_paths=["src/alpha.py", "tests/unit/test_changed.py"],
        touched=[_touched("s1", "src/alpha.py", "alpha")],
        impacted={
            "t1": _node("test_direct", "tests/unit/test_direct.py", 1, ["s1"]),
            "t2": _node("test_far", "tests/unit/test_far.py", 2, ["s1"]),
            "t3": _node("test_ran_far", "tests/unit/test_ran.py", 2, ["s1"]),
        },
        test_map=[
            {"test_path": "tests/unit/test_alpha_extra.py", "src_path": "src/alpha.py"},
            {
                "test_path": "tests/unit/test_router.py",
                "src_path": "src/alpha.py",
                "methods": ["content_reference"],
            },
            {
                "test_path": "tests/unit/test_cochanged.py",
                "src_path": "src/alpha.py",
                "methods": ["pr_cooccurrence"],
            },
            {
                "test_path": "tests/unit/test_ran_once.py",
                "src_path": "src/alpha.py",
                "methods": ["coverage"],
            },
        ],
        named={"tests/unit/test_alpha.py": "src/alpha.py"},
        coverage=[{"test_path": "tests/unit/test_ran.py", "roots": ["s1"], "confidence": 0.5}],
    )
    g = tg.build_gate(inp)
    assert [(r["test_path"], r["why"], r["must_run"]) for r in g.tests] == [
        ("tests/unit/test_changed.py", "changed_test", True),
        ("tests/unit/test_ran.py", "coverage", True),
        ("tests/unit/test_alpha.py", "stem_partner", True),
        ("tests/unit/test_direct.py", "static_call", True),
        ("tests/unit/test_cochanged.py", "test_map", False),
        ("tests/unit/test_far.py", "static_call", False),
        ("tests/unit/test_alpha_extra.py", "stem_partner", False),
        ("tests/unit/test_router.py", "test_map", False),
        ("tests/unit/test_ran_once.py", "test_map", False),
    ]
    # a measured row a longer chain also reaches keeps its flag
    assert g.tests[1]["hop"] == 2
    assert g.must_run_total == 4 and g.tests_total == 9
    # the count is over every row, not the ones `limit` keeps
    cut = tg.build_gate(replace(inp, limit=2))
    assert cut.must_run_total == 4 and [r["must_run"] for r in cut.tests] == [True, True]
    # a neighbour fills a short list and is about the file
    few = tg.build_gate(
        replace(
            inp,
            changed_paths=["src/alpha.py"],
            impacted={},
            test_map=[],
            named={},
            coverage=[],
            neighbors=[{"path": "tests/unit/test_near.py", "callees": 2}],
        )
    )
    assert [(r["why"], r["must_run"]) for r in few.tests] == [("file_neighbor", False)]


def _gate_row(path: str, why: str, must_run: bool) -> dict[str, Any]:
    run, unknown = tg.run_command_for(path)
    return {
        "test_path": path,
        "why": why,
        "evidence": f"{why} evidence",
        "run": run,
        "run_unknown": unknown,
        "must_run": must_run,
    }


def test_run_first_lists_only_tests_tied_to_the_change_in_the_gates_order() -> None:
    """A case's script and its expected output are one test, as are the files of one run
    command, under the stronger row; only a test that holds a `must_run` row is listed, at
    most `RUN_FIRST`, and the other rows it leaves out are counted, the gate's cut leads and
    the rows it did not return among them."""
    rows = [
        _gate_row("tests/cases/a.expected", "changed_test", True),
        {**_gate_row("tests/cases/a.sh", "changed_test", True), "run": "sh tests/cases/a.sh"},
        _gate_row("src/x/tests/check_x.cpp", "static_call", True),
        _gate_row("pkg/store/store_test.go", "coverage", True),
        _gate_row("pkg/store/load_test.go", "test_map", False),
        _gate_row("tests/unit/test_b.py", "stem_partner", False),
        _gate_row("tests/unit/test_c.py", "test_map", False),
        _gate_row("tests/unit/test_d.py", "test_map", False),
        _gate_row("tests/unit/test_e.py", "test_map", False),
    ]
    out = tg.run_first(rows, tests_total=9, must_run_total=4, tests_unnamed=3)
    assert [(t["test_path"], t["why"]) for t in out["tests"]] == [
        ("tests/cases/a.expected", "changed_test"),
        ("src/x/tests/check_x.cpp", "static_call"),
        ("pkg/store/store_test.go", "coverage"),
    ]
    # the expected output's test is run by its script's command
    assert out["tests"][0]["test_paths"] == ["tests/cases/a.expected", "tests/cases/a.sh"]
    assert out["tests"][0]["test_paths_total"] == 2
    assert out["tests"][0]["run"] == "sh tests/cases/a.sh" and not out["tests"][0]["run_unknown"]
    # a lead that runs by a listed test's command is that test's
    assert out["tests"][2]["run"] == "go test ./pkg/store/" and out["tests"][2]["test_paths"] == [
        "pkg/store/store_test.go",
        "pkg/store/load_test.go",
    ]
    # a test of one file names no `test_paths`
    assert "test_paths" not in out["tests"][1] and out["tests"][1]["run_unknown"]
    # 5 of the 9 rows are listed; 4 other rows and the 3 cut leads are left out
    assert (out["must_run_left_out"], out["others_left_out"]) == (0, 7)
    assert (
        out["note"]
        == "3 test(s) tied to the change; 7 other test file(s) left out: code.test_gate lists or counts them"
    )
    # with more must-run tests than the list holds, the rest are counted
    must = [_gate_row(f"pkg/m{i}/m_test.go", "coverage", True) for i in range(7)]
    many = tg.run_first(must, tests_total=7, must_run_total=7, tests_unnamed=0)
    assert (many["must_run_left_out"], many["others_left_out"]) == (2, 0)
    assert many["note"] == "5 test(s) tied to the change, 2 more tied file(s) left out"
    # a gate cut by its own limit: the rows it did not return are left out too
    cut = tg.run_first(rows[:2], tests_total=9, must_run_total=4, tests_unnamed=3)
    assert len(cut["tests"]) == 1
    assert (cut["must_run_left_out"], cut["others_left_out"]) == (2, 8)


def test_run_first_of_leads_only_names_none_and_says_so() -> None:
    """A gate whose rows are all leads gives no test to run first: the row counts them and
    says that none is tied to the change, and where the leads are."""
    leads = [
        _gate_row("tests/unit/test_c.py", "test_map", False),
        _gate_row("src/x/tests/check_x.cpp", "static_call", False),
    ]
    out = tg.run_first(leads, tests_total=2, must_run_total=0, tests_unnamed=4)
    assert out["tests"] == [] and (out["must_run_left_out"], out["others_left_out"]) == (0, 6)
    assert out["note"] == (
        "no test is tied to the change itself; 6 other test file(s) left out: code.test_gate lists or counts them"
    )
    none = tg.run_first([], tests_total=0, must_run_total=0, tests_unnamed=0)
    assert none["note"] == "no test is tied to the change itself"


def test_run_first_joins_a_command_less_file_to_the_test_of_its_name() -> None:
    """A command-less row joins the test that runs a file of its name, wherever that file
    stands, and a row joins the test of its run command before one of its name;
    command-less files of one name with no test of a command are one test of their own."""
    order = [
        _gate_row("tests/cases/a.expected", "changed_test", True),
        {**_gate_row("tests/cases/b.sh", "coverage", True), "run": "run-cases tests/cases"},
        {**_gate_row("tests/cases/a.sh", "static_call", True), "run": "run-cases tests/cases"},
    ]
    grouped = tg.run_first(order, tests_total=3, must_run_total=3, tests_unnamed=0)["tests"]
    assert [(t["test_paths"], t["run"], t["why"]) for t in grouped] == [
        (
            ["tests/cases/a.expected", "tests/cases/b.sh", "tests/cases/a.sh"],
            "run-cases tests/cases",
            "changed_test",
        )
    ]
    pair = [
        _gate_row("tests/cases/c.in", "changed_test", True),
        _gate_row("tests/cases/c.out", "changed_test", True),
    ]
    alone = tg.run_first(pair, tests_total=2, must_run_total=2, tests_unnamed=0)["tests"]
    assert [(t["test_paths"], t["run_unknown"]) for t in alone] == [
        (["tests/cases/c.in", "tests/cases/c.out"], True)
    ]


def test_run_first_counts_a_row_past_the_gates_tests_whatever_its_command() -> None:
    """The gate's counts are all the brief has of a row it did not return."""
    pkg = [_gate_row(f"pkg/a/f{i}_test.go", "changed_test", True) for i in range(3)]
    past = tg.run_first(pkg, tests_total=5, must_run_total=5, tests_unnamed=0)
    assert len(past["tests"]) == 1
    assert (past["must_run_left_out"], past["others_left_out"]) == (2, 0)


def test_run_first_names_five_paths_of_a_test_and_counts_all() -> None:
    many = [_gate_row(f"pkg/b/f{i}_test.go", "coverage", True) for i in range(7)]
    one_test = tg.run_first(many, tests_total=7, must_run_total=7, tests_unnamed=0)["tests"]
    assert len(one_test[0]["test_paths"]) == 5 and one_test[0]["test_paths_total"] == 7


def test_run_first_keeps_tests_of_one_name_with_different_commands_apart() -> None:
    pair = [
        _gate_row("web/a.test.ts", "coverage", True),
        _gate_row("web/a.spec.ts", "coverage", True),
    ]
    assert len(tg.run_first(pair, tests_total=2, must_run_total=2, tests_unnamed=0)["tests"]) == 2


def test_run_first_keeps_dotfiles_of_one_directory_apart() -> None:
    """A dotfile's name is its whole name, so `.env` and `.npmrc` share none."""
    dots = [
        {"test_path": "fixtures/.env", "why": "changed_test", "must_run": True, "run": ""},
        {"test_path": "fixtures/.npmrc", "why": "changed_test", "must_run": True, "run": ""},
    ]
    assert len(tg.run_first(dots, tests_total=2, must_run_total=2, tests_unnamed=0)["tests"]) == 2


def test_a_one_hop_row_whose_test_uses_no_touched_definition_is_a_lead() -> None:
    """A test double that overrides the change and a call of the function a touched nested
    function is defined in are one hop away and not `direct`: they come after the direct
    use and say `must_run: false`, beside a measured file the walk reaches the same way."""
    g = tg.build_gate(
        tg.GateInputs(
            changed_paths=["src/alpha.py"],
            touched=[_touched("s1", "src/alpha.py", "alpha")],
            impacted={
                "t1": _node("FakeAlpha.run", "tests/unit/test_double.py", 1, ["s1"], direct=False),
                "t2": _node(
                    "test_outer",
                    "tests/unit/test_outer.py",
                    1,
                    ["s1"],
                    direct=False,
                    via="enclosing",
                ),
                "t3": _node("test_d", "tests/unit/test_direct.py", 1, ["s1"]),
                "t4": _node("FakeRan.run", "tests/unit/test_ran.py", 1, ["s1"], direct=False),
            },
            test_map=[],
            coverage=[{"test_path": "tests/unit/test_ran.py", "roots": ["s1"], "confidence": 0.5}],
        )
    )
    assert [(r["test_path"], r["must_run"]) for r in g.tests] == [
        ("tests/unit/test_ran.py", True),
        ("tests/unit/test_direct.py", True),
        ("tests/unit/test_double.py", False),
        ("tests/unit/test_outer.py", False),
    ]
    assert g.must_run_total == 2


def test_a_file_row_is_built_from_its_surest_test() -> None:
    """A fake that overrides the change and a call of an enclosing function stand in the
    walk's order before a direct use in the same file: the row is the direct use's and says
    `must_run`. A file whose tests are all leads is ranked by its nearest one, so a second
    lead in a file never pushes it behind files with one."""
    g = tg.build_gate(
        tg.GateInputs(
            changed_paths=["src/alpha.py"],
            touched=[_touched("s1", "src/alpha.py", "alpha")],
            impacted={
                "f": _node("Fake.run", "tests/unit/test_w.py", 1, ["s1"], direct=False),
                "e": _node(
                    "test_outer",
                    "tests/unit/test_w.py",
                    1,
                    ["s1"],
                    direct=False,
                    via="enclosing",
                ),
                "d": _node("test_direct", "tests/unit/test_w.py", 1, ["s1"]),
                "b1": _node("Fake.run", "tests/unit/test_b.py", 1, ["s1"], direct=False),
                "b2": _node("test_far", "tests/unit/test_b.py", 2, ["s1"]),
                **{
                    f"o{i}": _node("Fake.run", f"tests/unit/test_o{i}.py", 1, ["s1"], direct=False)
                    for i in range(5)
                },
            },
            test_map=[],
        )
    )
    row = g.tests[0]
    assert row["test_path"] == "tests/unit/test_w.py" and row["must_run"] is True
    assert row["evidence"] == "test_direct reaches the change in 1 hop(s)" and "via" not in row
    assert row["callers"] == 3
    # the file with two leads ranks first among them, on its nearest test and its callers
    assert g.tests[1]["test_path"] == "tests/unit/test_b.py" and g.tests[1]["hop"] == 1
    assert g.tests_unnamed == 2


def test_a_test_that_calls_a_helper_using_the_change_is_the_first_lead() -> None:
    """A fixture under a test directory that builds the changed class is a helper: a test
    that takes it reaches the change in two hops, so its row is a lead, ranked before the
    helper's own row, which no recipe runs, and before a test that only reaches the change.
    A helper no indexed test calls cannot be told from a test and says `must_run`; a changed
    helper is a changed test."""
    fixture = tg.GateInputs(
        changed_paths=["src/repo.py"],
        touched=[_touched("s1", "src/repo.py", "Repo.__init__")],
        impacted={
            "h": _node("repo", "tests/conftest.py", 1, ["s1"], via="fixture"),
            "u1": _node("test_open", "tests/unit/test_open.py", 2, ["s1"], callees=["h"]),
            "u2": _node("test_close", "tests/unit/test_close.py", 2, ["s1"], callees=["h"]),
            "f": _node("test_far", "tests/unit/test_far.py", 2, ["s1"]),
        },
        test_map=[],
    )
    g = tg.build_gate(fixture)
    assert [(r["test_path"], r["must_run"]) for r in g.tests] == [
        ("tests/unit/test_close.py", False),
        ("tests/unit/test_open.py", False),
        ("tests/conftest.py", False),
        ("tests/unit/test_far.py", False),
    ]
    assert g.must_run_total == 0
    uncalled = replace(fixture, impacted={"h": fixture.impacted["h"]})
    assert [(r["test_path"], r["must_run"]) for r in tg.build_gate(uncalled).tests] == [
        ("tests/conftest.py", True)
    ]
    changed = tg.build_gate(replace(uncalled, changed_paths=["src/repo.py", "tests/conftest.py"]))
    assert (changed.tests[0]["test_path"], changed.tests[0]["why"]) == (
        "tests/conftest.py",
        "changed_test",
    )
    # a source function that uses the change is no helper: a test calling it is a lead
    source = replace(
        fixture,
        impacted={
            "p": _node("open_repo", "src/open.py", 1, ["s1"]),
            "u": _node("test_open", "tests/unit/test_open.py", 2, ["s1"], callees=["p"]),
        },
    )
    assert [(r["test_path"], r["must_run"]) for r in tg.build_gate(source).tests] == [
        ("tests/unit/test_open.py", False)
    ]


def _layered(touched: list[dict[str, Any]]) -> tg.GateInputs:
    return tg.GateInputs(changed_paths=["src/repo.py"], touched=touched, impacted={}, test_map=[])


def test_a_row_names_its_test_that_uses_the_change_and_the_helper_limits_hold() -> None:
    """A file's row names the test that runs the change through a helper, not the helper,
    and is a lead: the test reaches the change in two hops. A fixture built on a fixture is
    a helper when the walk reaches its tests (depth 3), and reads as a test when they sit
    past the last hop (depth 2), two hops away too. A test another test calls reads as a
    helper."""
    s1 = [_touched("s1", "src/repo.py", "Repo.__init__")]
    same_file = tg.build_gate(
        tg.GateInputs(
            changed_paths=["src/repo.py"],
            touched=s1,
            impacted={
                "h": _node("tests.test_foo::_make", "tests/unit/test_foo.py", 1, ["s1"]),
                "t": _node(
                    "tests.test_foo::test_a", "tests/unit/test_foo.py", 2, ["s1"], callees=["h"]
                ),
            },
            test_map=[],
        )
    )
    [row] = same_file.tests
    assert row["must_run"] is False and row["hop"] == 2
    assert row["evidence"].startswith("tests.test_foo::test_a ")
    layered = tg.build_gate(
        tg.GateInputs(
            changed_paths=["src/repo.py"],
            touched=s1,
            impacted={
                "r": _node("repo", "tests/conftest.py", 1, ["s1"], via="fixture"),
                "c": _node("client", "tests/conftest.py", 2, ["s1"], callees=["r"]),
            },
            test_map=[],
        )
    )
    assert [(r["test_path"], r["must_run"]) for r in layered.tests] == [
        ("tests/conftest.py", False)
    ]
    two_files = tg.build_gate(
        replace(
            _layered(s1),
            impacted={
                "r": _node("repo", "tests/conftest.py", 1, ["s1"], via="fixture"),
                "c": _node("client", "tests/unit/conftest.py", 2, ["s1"], callees=["r"]),
            },
        )
    )
    assert [(r["test_path"], r["must_run"]) for r in two_files.tests] == [
        ("tests/unit/conftest.py", False),
        ("tests/conftest.py", False),
    ]
    deep = tg.build_gate(
        replace(
            _layered(s1),
            impacted={
                "r": _node("repo", "tests/conftest.py", 1, ["s1"], via="fixture"),
                "c": _node("client", "tests/conftest.py", 2, ["s1"], callees=["r"]),
                "i": _node("test_flow", "tests/integration/test_flow.py", 3, ["s1"], callees=["c"]),
            },
        )
    )
    assert [(r["test_path"], r["must_run"]) for r in deep.tests] == [
        ("tests/integration/test_flow.py", False),
        ("tests/conftest.py", False),
    ]
    # a fixture that uses the change only through a source function passes nothing on
    source = tg.build_gate(
        replace(
            _layered(s1),
            impacted={
                "m": _node("make_client", "src/app.py", 1, ["s1"]),
                "c": _node("client", "tests/conftest.py", 2, ["s1"], callees=["m"]),
                "i": _node("test_flow", "tests/integration/test_flow.py", 3, ["s1"], callees=["c"]),
            },
        )
    )
    assert [(r["test_path"], r["must_run"]) for r in source.tests] == [
        ("tests/conftest.py", False),
        ("tests/integration/test_flow.py", False),
    ]
    called = tg.build_gate(
        tg.GateInputs(
            changed_paths=["src/repo.py"],
            touched=s1,
            impacted={
                "a": _node("test_roundtrip", "tests/unit/test_a.py", 1, ["s1"]),
                "b": _node("test_large", "tests/unit/test_b.py", 1, ["s1"], callees=["a"]),
            },
            test_map=[],
        )
    )
    assert [(r["test_path"], r["must_run"]) for r in called.tests] == [
        ("tests/unit/test_b.py", True),
        ("tests/unit/test_a.py", False),
    ]


def test_a_row_names_the_end_of_its_call_chain() -> None:
    """A row's `via` is what its chain of calls ends at, not what the node's first edge
    reached: a test that builds a subclass reaches the touched constructor, and a test that
    also uses the change itself reaches no enclosing function."""
    g = tg.build_gate(
        tg.GateInputs(
            changed_paths=["src/alpha.py"],
            touched=[_touched("s1", "src/alpha.py", "alpha")],
            impacted={
                "b": _node(
                    "test_builds_sub",
                    "tests/unit/test_sub.py",
                    2,
                    ["s1"],
                    call_hop=2,
                    call_via="constructor",
                ),
                "e": _node(
                    "test_both",
                    "tests/unit/test_both.py",
                    1,
                    ["s1"],
                    call_hop=1,
                    call_via="enclosing",
                    via="enclosing",
                ),
            },
            test_map=[],
        )
    )
    rows = {r["test_path"]: r for r in g.tests}
    assert rows["tests/unit/test_sub.py"]["via"] == "constructor"
    assert "via" not in rows["tests/unit/test_both.py"]
    assert rows["tests/unit/test_both.py"]["must_run"] is True


def test_a_direct_caller_in_any_test_file_says_must_run() -> None:
    """A direct caller in a test file no name rule or run recipe knows, such as a Cargo
    integration test, a Java `IT` class or a Ruby spec, says `must_run`."""
    g = tg.build_gate(
        tg.GateInputs(
            changed_paths=["src/lib.rs"],
            touched=[_touched("s1", "src/lib.rs", "parse")],
            impacted={
                "r": _node("api::parses", "tests/api.rs", 1, ["s1"]),
                "j": _node("WidgetIT.parses", "src/test/java/a/common/WidgetIT.java", 1, ["s1"]),
                "b": _node("parses", "spec/helpers/users_helper_spec.rb", 1, ["s1"]),
            },
            test_map=[],
        )
    )
    assert [(r["test_path"], r["must_run"]) for r in g.tests] == [
        ("spec/helpers/users_helper_spec.rb", True),
        ("src/test/java/a/common/WidgetIT.java", True),
        ("tests/api.rs", True),
    ]


def test_the_cut_of_leads_never_drops_a_row_that_says_must_run() -> None:
    """Six co-changed test files beside a direct chain and the module's own test file
    reached only through another definition: four co-changes are named as leads, and the
    chain and the named file, which say `must_run`, are kept first."""
    cochanged = [
        {
            "test_path": f"tests/unit/test_co_{i}.py",
            "src_path": "src/alpha.py",
            "methods": ["pr_cooccurrence"],
        }
        for i in range(6)
    ]
    g = tg.build_gate(
        tg.GateInputs(
            changed_paths=["src/alpha.py"],
            touched=[_touched("s1", "src/alpha.py", "alpha")],
            impacted={
                "t1": _node("test_far", "tests/unit/test_alpha.py", 2, ["s1"]),
                "t2": _node("test_d", "tests/unit/test_direct.py", 1, ["s1"]),
            },
            test_map=cochanged,
            named={"tests/unit/test_alpha.py": "src/alpha.py"},
        )
    )
    rows = [(r["test_path"], r["must_run"]) for r in g.tests]
    assert rows == [
        ("tests/unit/test_alpha.py", True),
        ("tests/unit/test_direct.py", True),
        *[(f"tests/unit/test_co_{i}.py", False) for i in range(4)],
    ]
    assert (g.must_run_total, g.tests_unnamed) == (2, 2)


def test_coverage_rows_put_a_chain_linked_file_first_then_the_more_specific() -> None:
    """Every file here executes the definition. The one a call chain names a test in is
    first and keeps the test's name; the others follow by the specificity of their map
    row, not by path."""
    inp = tg.GateInputs(
        changed_paths=["src/app.py"],
        touched=[_touched("s1", "src/app.py", "App::run")],
        impacted={
            "t1": _node("test_run", "tests/test_z_app.py", 1, ["s1"]),
            "t2": _node("test_run_twice", "tests/test_z_app.py", 1, ["s1"]),
        },
        test_map=[],
        measured={"s1": {"executed": True, "commit": "c1"}},
        coverage=[
            {"test_path": "tests/test_a_client.py", "roots": ["s1"], "confidence": 0.3},
            {"test_path": "tests/test_b_views.py", "roots": ["s1"], "confidence": 0.9},
            {"test_path": "tests/test_z_app.py", "roots": ["s1"], "confidence": 0.4},
        ],
    )
    g = tg.build_gate(inp)
    assert [(r["test_path"], r["why"]) for r in g.tests] == [
        ("tests/test_z_app.py", "coverage"),
        ("tests/test_b_views.py", "coverage"),
        ("tests/test_a_client.py", "coverage"),
    ]
    first = g.tests[0]
    assert (first["hop"], first["callers"], first["confidence"]) == (1, 2, 0.4)
    assert first["evidence"] == (
        "a coverage run measured it executing App::run; test_run reaches the change in 1 hop(s)"
    )


def test_a_map_row_follows_the_call_chain_rows_and_its_stem_partner() -> None:
    g = tg.build_gate(
        tg.GateInputs(
            changed_paths=["src/alpha.py"],
            touched=[_touched("s1", "src/alpha.py", "alpha")],
            impacted={"t": _node("test_x", "tests/unit/test_chain.py", 1, ["s1"])},
            test_map=[
                {
                    "test_path": "tests/unit/test_low.py",
                    "src_path": "src/alpha.py",
                    "confidence": 0.2,
                },
                {
                    "test_path": "tests/unit/test_high.py",
                    "src_path": "src/alpha.py",
                    "confidence": 0.9,
                },
                {
                    "test_path": "tests/unit/test_alpha.py",
                    "src_path": "src/alpha.py",
                    "confidence": 0.1,
                },
            ],
        )
    )
    assert [(r["test_path"], r["why"]) for r in g.tests] == [
        ("tests/unit/test_chain.py", "static_call"),
        ("tests/unit/test_alpha.py", "stem_partner"),
        ("tests/unit/test_high.py", "test_map"),
        ("tests/unit/test_low.py", "test_map"),
    ]
    assert g.tests[2]["confidence"] == 0.9


def test_file_neighbours_fill_a_short_list_and_take_no_rows_place() -> None:
    """Thirty neighbour files beside one test-map row: the map row is listed first, and the
    neighbours fill the list to four, whatever the page limit."""
    neighbors = [{"path": f"tests/test_n{i:02}.py", "callees": 30 - i} for i in range(30)]
    mapped = {"test_path": "tests/test_history.py", "src_path": "src/a.py", "confidence": 0.3}

    def gate(**kw: Any) -> tg.Gate:
        return tg.build_gate(
            tg.GateInputs(
                changed_paths=["src/a.py"],
                touched=[_touched("s1", "src/a.py", "a")],
                impacted=kw.get("impacted", {}),
                test_map=kw.get("test_map", []),
                neighbors=neighbors,
                limit=30,
            )
        )

    g = gate(test_map=[mapped])
    assert [(r["test_path"], r["why"]) for r in g.tests] == [
        ("tests/test_history.py", "test_map"),
        ("tests/test_n00.py", "file_neighbor"),
        ("tests/test_n01.py", "file_neighbor"),
        ("tests/test_n02.py", "file_neighbor"),
    ]
    assert g.tests_total == 4 and g.tests[1]["callees"] == 30
    # With nothing else known the four neighbours that call the most of the file are the
    # lead, and the other twenty-six are counted; beside the map row, a lead too,
    # twenty-seven.
    alone = gate()
    assert [r["test_path"] for r in alone.tests] == [f"tests/test_n0{i}.py" for i in range(4)]
    assert (alone.tests_unnamed, g.tests_unnamed) == (26, 27)
    # Four tests a call chain links leave room for none.
    linked = {f"t{i}": _node(f"test_{i}", f"tests/test_linked_{i}.py", 1, ["s1"]) for i in range(4)}
    assert {r["why"] for r in gate(impacted=linked).tests} == {"static_call"}


def test_the_file_named_after_an_edited_module_leads_the_rows_the_index_derives() -> None:
    """`tests/test_state.py` is named after the edited module. Three of its tests call the
    touched class and thirty of another file's do: the named file is still first, behind
    the changed test and the measured one, and keeps the fields of its call chain."""
    impacted = {
        **{f"o{i}": _node(f"test_o{i}", "tests/test_ops.py", 1, ["s1"]) for i in range(30)},
        **{f"s{i}": _node(f"test_s{i}", "tests/test_state.py", 1, ["s1"]) for i in range(3)},
    }
    g = tg.build_gate(
        tg.GateInputs(
            changed_paths=["pkg/state.py", "pkg/other.py", "tests/test_edited.py"],
            touched=[_touched("s1", "pkg/state.py", "State")],
            impacted=impacted,
            test_map=[],
            named={"tests/test_state.py": "pkg/state.py", "tests/test_other.py": "pkg/other.py"},
            measured={"s1": {"executed": True, "commit": "c1"}},
            coverage=[{"test_path": "tests/test_ran.py", "roots": ["s1"], "confidence": 0.5}],
        )
    )
    assert [(r["test_path"], r["why"], r.get("named_for", "")) for r in g.tests] == [
        ("tests/test_edited.py", "changed_test", ""),
        ("tests/test_ran.py", "coverage", ""),
        ("tests/test_state.py", "static_call", "pkg/state.py"),
        ("tests/test_other.py", "stem_partner", "pkg/other.py"),
        ("tests/test_ops.py", "static_call", ""),
    ]
    chained, by_name = g.tests[2], g.tests[3]
    assert (chained["hop"], chained["callers"], chained["links_to"]) == (1, 3, ["State"])
    assert by_name["evidence"] == "named after pkg/other.py"
    assert by_name["src_path"] == "pkg/other.py" and "hop" not in by_name
    assert by_name["run"] == "pytest tests/test_other.py" and g.tests_unnamed == 0


def _leads(**kw: Any) -> tg.Gate:
    return tg.build_gate(
        tg.GateInputs(
            changed_paths=["src/a.py"],
            touched=[_touched("s1", "src/a.py", "Base")],
            impacted=kw.get("impacted", {}),
            test_map=kw.get("test_map", []),
            neighbors=kw.get("neighbors", []),
            named=kw.get("named", {}),
        )
    )


def _chains(callers: list[int], hop: int = 2) -> dict[str, dict[str, Any]]:
    """One test file per entry, with that many tests reaching the change at `hop`."""
    return {
        f"f{f}t{t}": _node(f"test_{f}_{t}", f"tests/test_f{f:02}.py", hop, ["s1"])
        for f, n in enumerate(callers)
        for t in range(n)
    }


def test_a_change_with_nothing_but_leads_names_four_and_counts_the_rest() -> None:
    """A base class every test reaches through its subclasses: thirty-six test files, none
    of which calls it. The four with the most tests on the chain are named."""
    g = _leads(impacted=_chains([9, 7, 6, 6, *[4] * 3, *[1] * 29]))
    assert [(r["test_path"], r["callers"]) for r in g.tests] == [
        ("tests/test_f00.py", 9),
        ("tests/test_f01.py", 7),
        ("tests/test_f02.py", 6),
        ("tests/test_f03.py", 6),
    ]
    assert (g.tests_total, g.tests_unnamed, g.obligations) == (4, 32, True)
    # Four leads or fewer are all named.
    few = _leads(impacted=_chains([2, 1, 1, 1]))
    assert (len(few.tests), few.tests_unnamed) == (4, 0)


def test_the_cut_does_not_fall_between_neighbours_of_one_strength() -> None:
    """Seven files that each call one other definition of the edited file: the first four
    by path are no better a lead than the other three, so none is named."""
    ones = [{"path": f"tests/test_n{i}.py", "callees": 1} for i in range(7)]
    g = _leads(neighbors=ones)
    assert (g.tests, g.tests_total, g.tests_unnamed, g.obligations) == ([], 0, 7, False)
    # The files the order does tell apart from the first one left out stay.
    g = _leads(neighbors=[{"path": "tests/test_most.py", "callees": 5}, *ones])
    assert [r["test_path"] for r in g.tests] == ["tests/test_most.py"]
    assert g.tests_unnamed == 7
    # Chains come before neighbours, and every neighbour is counted.
    g = _leads(
        impacted=_chains([3, 2]), neighbors=[{"path": "tests/test_most.py", "callees": 5}, *ones]
    )
    assert [r["why"] for r in g.tests] == ["static_call", "static_call", "file_neighbor"]
    assert g.tests_unnamed == 7


def test_chains_of_one_strength_are_cut_by_path() -> None:
    """Five files with one test each that reaches the touched definition in two calls: a
    chain links a test to it, so four are named, the path deciding, and the change the
    index calls `linked` has tests to run."""
    g = _leads(impacted=_chains([1] * 5))
    assert [r["test_path"] for r in g.tests] == [f"tests/test_f0{i}.py" for i in range(4)]
    assert (g.tests_total, g.tests_unnamed, g.obligations) == (4, 1, True)
    assert (g.states, g.unlinked) == ({"s1": "linked"}, [])
    # The tie at the cut is below a stronger chain too.
    g = _leads(impacted=_chains([3, 2, 2, 2, 2, 1]))
    assert [r["callers"] for r in g.tests] == [3, 2, 2, 2] and g.tests_unnamed == 2
    # Neighbours of one strength beside chains are left out, and the chains stay.
    ones = [{"path": f"tests/test_n{i}.py", "callees": 1} for i in range(7)]
    g = _leads(impacted=_chains([1] * 3), neighbors=ones)
    assert [r["why"] for r in g.tests] == ["static_call"] * 3 and g.tests_unnamed == 7


def test_the_leads_beside_a_row_that_is_not_one_are_cut_to_four() -> None:
    """A test that calls the touched definition itself or a file named after the edited
    module is always named; the leads beside it (chains of two or more calls, test-map
    rows, neighbours) are cut to the strongest four, and neighbours only fill the list to
    four."""
    far = _chains([2] * 10)
    ones = [{"path": f"tests/test_n{i}.py", "callees": 1} for i in range(7)]
    direct = _leads(impacted={**far, "d": _node("test_d", "tests/test_direct.py", 1, ["s1"])})
    assert [r["test_path"] for r in direct.tests] == [
        "tests/test_direct.py",
        *[f"tests/test_f0{i}.py" for i in range(4)],
    ]
    assert (direct.tests_total, direct.tests_unnamed) == (5, 6)
    named = _leads(impacted=far, neighbors=ones, named={"tests/test_a.py": "src/a.py"})
    assert (len(named.tests), named.tests_unnamed) == (5, 6)
    assert named.tests[0]["named_for"] == "src/a.py"
    # The named file reached in two calls is no lead: it is first, beside four leads.
    far_named = _leads(impacted=far, named={"tests/test_f07.py": "src/a.py"})
    assert [r["test_path"] for r in far_named.tests] == [
        "tests/test_f07.py",
        *[f"tests/test_f0{i}.py" for i in range(4)],
    ]
    assert (far_named.tests[0]["why"], far_named.tests_unnamed) == ("static_call", 5)
    assert [r["must_run"] for r in far_named.tests] == [True, False, False, False, False]
    # Beside it, neighbours only fill the list to four, as beside any row that is no lead
    distinct = [{"path": f"tests/test_n{i}.py", "callees": 9 - i} for i in range(6)]
    beside = _leads(
        impacted=_chains([2]), named={"tests/test_f00.py": "src/a.py"}, neighbors=distinct
    )
    assert [(r["test_path"], r["why"]) for r in beside.tests] == [
        ("tests/test_f00.py", "static_call"),
        *[(f"tests/test_n{i}.py", "file_neighbor") for i in range(3)],
    ]
    assert (beside.must_run_total, beside.tests_unnamed) == (1, 0)
    # A map row is named before neighbours of one strength, which name none.
    mapped = {"test_path": "tests/test_history.py", "src_path": "src/a.py", "confidence": 0.3}
    filled = _leads(test_map=[mapped], neighbors=ones)
    assert [r["why"] for r in filled.tests] == ["test_map"] and filled.tests_unnamed == 7


def test_a_test_changed_with_the_file_is_named_ahead_of_longer_call_chains() -> None:
    """Beside a direct test and four chains of two calls, the test-map row of a test that
    changed together with the file is named after the direct test and the longer chains
    give way to it; a test-map row that only names the file does not."""
    direct = {"d": _node("test_d", "tests/test_direct.py", 1, ["s1"])}
    rows = {**_chains([2] * 4), **direct}
    cochange = {
        "test_path": "tests/test_history.py",
        "src_path": "src/a.py",
        "confidence": 0.2,
        "methods": ["pr_cooccurrence"],
    }
    gate = _leads(impacted=rows, test_map=[cochange])
    assert [r["test_path"] for r in gate.tests] == [
        "tests/test_direct.py",
        "tests/test_history.py",
        *[f"tests/test_f0{i}.py" for i in range(3)],
    ]
    assert gate.tests_unnamed == 1
    named = _leads(impacted=rows, test_map=[{**cochange, "methods": ["path_convention"]}])
    assert "tests/test_history.py" not in [r["test_path"] for r in named.tests]


def test_a_test_changed_with_the_file_ranks_after_a_test_that_uses_it_through_a_helper() -> None:
    """A co-change test-map row stands after a lead whose test uses the change through a
    helper, two hops away, and ahead of a chain of two calls that uses no helper."""
    rows = {
        **_chains([2]),
        "h": _node("make_base", "tests/test_helped.py", 1, ["s1"]),
        "u": _node("test_helped", "tests/test_helped.py", 2, ["s1"], callees=["h"]),
    }
    cochange = {
        "test_path": "tests/test_history.py",
        "src_path": "src/a.py",
        "confidence": 0.2,
        "methods": ["pr_cooccurrence"],
    }
    gate = _leads(impacted=rows, test_map=[cochange])
    assert [r["test_path"] for r in gate.tests] == [
        "tests/test_helped.py",
        "tests/test_history.py",
        "tests/test_f00.py",
    ]
    assert not any(r["must_run"] for r in gate.tests)


def test_map_rows_rank_by_what_ties_them_to_the_file_and_are_cut_beside_a_changed_test() -> None:
    """A changed test beside ninety-three map rows of one source file: the row that changed
    with the file, then the rows that name it, then a suite only a coverage run ties to it,
    whatever their confidence; four are named and the rest counted."""
    src, q = "src/Functions/serverSetting.cpp", "tests/queries/0_stateless/"
    suite = [
        {
            "test_path": f"{q}00534_functions_bad_arguments{i:02}.sh",
            "src_path": src,
            "confidence": 0.9,
            "methods": ["coverage"],
        }
        for i in range(90)
    ]
    tied = [
        (f"{q}03400_get_server_setting.sql", 0.7, ["content_reference", "path_convention"]),
        (f"{q}04241_live_values.sql", 0.6, ["path_convention", "pr_cooccurrence"]),
        (f"{q}03401_reads.sql", 0.5, ["content_reference", "coverage"]),
    ]
    rows = [{"test_path": p, "src_path": src, "confidence": c, "methods": m} for p, c, m in tied]
    g = tg.build_gate(
        tg.GateInputs(
            changed_paths=[src, f"{q}04242_new.sql"],
            touched=[_touched("s1", src, "DB::FunctionGetServerSetting::executeImpl")],
            impacted={},
            test_map=[*suite, *rows],
            limit=30,
        )
    )
    assert [(r["test_path"].removeprefix(q), r["why"]) for r in g.tests] == [
        ("04242_new.sql", "changed_test"),
        ("04241_live_values.sql", "test_map"),
        ("03400_get_server_setting.sql", "test_map"),
        ("03401_reads.sql", "test_map"),
        ("00534_functions_bad_arguments00.sh", "test_map"),
    ]
    assert (g.tests_total, g.tests_unnamed) == (5, 89)
    assert g.tests[1]["evidence"] == "test map (path_convention, pr_cooccurrence), confidence 0.60"


def test_static_rows_put_the_file_with_more_links_and_more_tests_first() -> None:
    """Within a hop, the file whose tests link to more of the touched definitions is first,
    then the one with more tests doing so: a module's own test file before a bystander."""
    inp = tg.GateInputs(
        changed_paths=["src/a.py"],
        touched=[_touched("s1", "src/a.py", "m::A::__init__"), _touched("s2", "src/a.py", "m::f")],
        impacted={
            "a1": _node("tests.test_a::test_one", "tests/test_a.py", 1, ["s1"], via="constructor"),
            "a2": _node("tests.test_a::test_two", "tests/test_a.py", 1, ["s1"]),
            "b1": _node("tests.test_b::test_b", "tests/test_b.py", 1, ["s1", "s2"]),
            "0": _node("tests.aaa::test_one_call", "tests/aaa.py", 1, ["s1"]),
            "far": _node("tests.test_far::test_far", "tests/test_far.py", 2, ["s1", "s2"]),
        },
        test_map=[],
    )
    g = tg.build_gate(inp)
    assert [r["test_path"] for r in g.tests] == [
        "tests/test_b.py",  # links to both touched definitions
        "tests/test_a.py",  # two tests link to one
        "tests/aaa.py",  # one test links to one
        "tests/test_far.py",  # a hop further, whatever it links to
    ]
    by_path = {r["test_path"]: r for r in g.tests}
    assert by_path["tests/test_b.py"]["links_to"] == ["m::A::__init__", "m::f"]
    assert by_path["tests/test_a.py"]["callers"] == 2
    assert by_path["tests/test_a.py"]["via"] == "constructor"
    assert "via" not in by_path["tests/test_b.py"]


def test_untested_needs_a_measurement_and_unlinked_needs_no_link() -> None:
    inp = tg.GateInputs(
        changed_paths=["src/a.py", "src/b.py", "src/c.py", "src/d.py", "src/e.py"],
        touched=[
            _touched("s1", "src/a.py", "a"),
            _touched("s2", "src/b.py", "b"),
            _touched("s3", "src/c.py", "c"),
            _touched("s4", "src/d.py", "d"),
            _touched("s5", "src/e.py", "e"),
        ],
        impacted={
            # a test reaches s3 through the graph in two hops, and s5 in one
            "t": _node("test_c", "tests/x/test_other.py", 2, ["s3", "s5"]),
        },
        test_map=[
            {"test_path": "tests/unit/test_a.py", "src_path": "src/a.py", "confidence": 0.7},
        ],
        neighbors=[{"path": "tests/unit/test_b_neighbor.py", "callees": 4}],
        measured={
            "s4": {"executed": True, "commit": "abc"},
            "s5": {"executed": False, "commit": "abc"},
        },
    )
    g = tg.build_gate(inp)
    # s1 has only a test-map row and s2 only a file neighbour: both are about the file.
    # s3 is linked by a call chain. s4 was measured executed. s5 was measured unexecuted,
    # whatever the graph says.
    assert [u["qualified_name"] for u in g.unlinked] == ["a", "b"]
    assert g.untested == [
        {"qualified_name": "e", "path": "src/e.py", "start_line": 1, "commit": "abc"}
    ]
    assert (g.unlinked_total, g.untested_total, g.unmeasured) == (2, 1, 3)
    assert {r["why"] for r in g.tests} == {"static_call", "file_neighbor", "test_map"}
    # the same sorting, one word per definition
    assert g.states == {
        "s1": "unlinked",
        "s2": "unlinked",
        "s3": "linked",
        "s4": "executed",
        "s5": "unexecuted",
    }


def test_unlinked_alone_is_no_obligation() -> None:
    g = tg.build_gate(
        tg.GateInputs(
            changed_paths=["src/a.py"],
            touched=[_touched("s1", "src/a.py", "a")],
            impacted={},
            test_map=[],
        )
    )
    assert [u["qualified_name"] for u in g.unlinked] == ["a"]
    assert g.tests == [] and g.untested == [] and g.obligations is False


def test_gate_caps_and_reports_totals() -> None:
    inp = tg.GateInputs(
        changed_paths=["src/a.py"],
        touched=[_touched(f"s{i}", f"src/f{i}.py") for i in range(5)],
        impacted={},
        test_map=[
            {"test_path": f"tests/unit/test_{i}.py", "src_path": "src/a.py", "confidence": 0.5}
            for i in range(4)
        ],
        measured={
            "s0": {"executed": False, "commit": "c"},
            "s1": {"executed": False, "commit": "c"},
        },
        limit=1,
    )
    g = tg.build_gate(inp)
    assert len(g.tests) == 1 and g.tests_total == 4
    assert len(g.untested) == 1 and g.untested_total == 2
    assert len(g.unlinked) == 1 and g.unlinked_total == 3


def test_no_change_no_obligations() -> None:
    g = tg.build_gate(tg.GateInputs(changed_paths=[], touched=[], impacted={}, test_map=[]))
    assert g.obligations is False and g.tests == [] and g.untested == [] and g.unlinked == []


# ---- handler over a fake repo ----------------------------------------------------


def _sym(
    sid: str, name: str, path: str, start: int, end: int, kind: str = "function"
) -> dict[str, Any]:
    return {
        "symbol_id": sid,
        "qualified_name": name,
        "name": name.split("::")[-1],
        "kind": kind,
        "path": path,
        "start_line": start,
        "end_line": end,
        "tier": "scip",
        "signature": "",
        "doc_comment": "",
    }


def _edge(frm: str, to: str, fq: str, path: str, kind: str = "calls") -> dict[str, Any]:
    return {
        "from_symbol_id": frm,
        "to_symbol_id": to,
        "from_qualified_name": fq,
        "to_qualified_name": "",
        "path": path,
        "line": 5,
        "tier": "scip",
        "edge_kind": kind,
        "confidence": 1.0,
    }


class _Repo:
    async def scip_stale_sample(self, org, ns, tier=None, *, limit=3):
        return set(getattr(self, "marks", set()))

    async def scip_stale_paths(self, org, ns, paths):
        return {p for p in paths if p in getattr(self, "stale_paths", set())}

    def __init__(self) -> None:
        self.symbols = [
            _sym("sA", "DB::A::f", "src/A.cpp", 10, 20),
            _sym("sB", "DB::A::g", "src/A.cpp", 40, 60),  # not in the hunks
        ]
        self.callers = {
            "sA": [_edge("sX", "sA", "DB::X::x", "src/X.cpp")],
            "sX": [_edge("tT", "sX", "TEST_F(Parts, x)", "src/tests/gtest_parts.cpp")],
        }
        self.neighbors: list[dict[str, Any]] = []
        self.named_paths: list[str] = []
        self.named_stems: list[str] = []
        self.neighbor_limit = 0
        self.neighbor_ids: list[str] = []
        self.neighbor_definitions: dict[str, str] = {}
        self.coverage_files: dict[str, dict[str, Any]] = {}
        self.coverage_rows: list[dict[str, Any]] = []
        self.coverage_limit = 2000
        self.kinds: tuple[str, ...] = ()
        # `code_test_map` rows by method; the store's read returns them without it
        self.map_rows: list[dict[str, Any]] = [
            {
                "test_path": "tests/queries/0_stateless/01234_a.sql",
                "src_path": "src/A.cpp",
                "confidence": 0.8,
                "method": "include_graph",
            }
        ]

    async def functions_for_paths(self, org, ns, paths, *, kinds=(), with_revision=False, **_kw):
        """As the store answers: the two tiers' rows of a definition folded into one, and
        with a revision only when both were parsed at one commit (`parsed_at` on a row,
        the indexed commit otherwise)."""
        self.kinds = self.kinds or tuple(kinds)
        rows = []
        for s in self.symbols:
            if s["path"] in paths and s["kind"] in kinds:
                row = {k: v for k, v in s.items() if k != "parsed_at"}
                rows.append(
                    {**row, "extent_commit": s.get("parsed_at", "c" * 40)} if with_revision else row
                )
        return _prefer_scip(rows)

    async def edges_for_symbols(
        self, org, ns, ids, *, direction, edge_kinds=None, limit=200, min_confidence=0.0
    ):
        assert direction == "callers"
        return [e for sid in ids for e in self.callers.get(sid, [])]

    async def test_files_calling(self, org, ns, definitions, *, limit):
        self.neighbor_ids = list(definitions)
        self.neighbor_definitions = dict(definitions)
        self.neighbor_limit = limit
        return self.neighbors[:limit]

    async def test_paths_named(self, org, ns, stems, *, limit=2000):
        self.named_stems = list(stems)
        return self.named_paths

    async def test_map_for(self, org, ns, paths, *, limit=30, coverage=True):
        return [
            {k: v for k, v in r.items() if k != "method"}
            for r in self.map_rows
            if coverage or r["method"] != "coverage"
        ][:limit]

    async def coverage_files_for(self, org, ns, paths):
        return {p: f for p, f in self.coverage_files.items() if p in paths}

    async def coverage_rows_for(self, org, ns, paths):
        rows = [r for r in self.coverage_rows if r["src_path"] in paths][: self.coverage_limit]
        return rows, len(rows) >= self.coverage_limit

    async def get_state(self, org, ns, key):
        return "c" * 40

    async def file_rows_for_paths(self, org, ns, paths):
        return {p: {"indexed_commit": "c" * 40} for p in paths}


@pytest.fixture
def intel(monkeypatch: pytest.MonkeyPatch):
    import server.code.app.symbol.gate as h

    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_org", "o")
    monkeypatch.setattr(settings, "code_namespace", "n")
    monkeypatch.setattr(h, "schedule_code_trace", lambda **kw: None)
    return h


_DIFF = """diff --git a/src/A.cpp b/src/A.cpp
--- a/src/A.cpp
+++ b/src/A.cpp
@@ -12,3 +12,4 @@ void DB::A::f()
+  x();
"""


async def _gate(intel, repo: _Repo, **kw: Any):
    from server.code.api.models_testing import CodeTestGateInput

    with patch.object(intel, "CodeRepo", return_value=repo):
        return await intel.handle_code_test_gate(CodeTestGateInput(org="o", namespace="n", **kw))


async def test_handler_diff_shape_walks_roots_to_tests(intel) -> None:
    repo = _Repo()
    repo.neighbors = [{"path": "src/tests/gtest_g.cpp", "callees": 1}]
    out = await _gate(intel, repo, diff=_DIFF, depth=2)
    assert out.changed_files == ["src/A.cpp"]
    # the added line sits in f (lines 10-20), not in g (40-60)
    assert [t["qualified_name"] for t in out.touched_symbols] == ["DB::A::f"]
    assert "symbol_id" not in out.touched_symbols[0]
    assert repo.kinds == ("function", "method", "fixture", "class")
    # the neighbours are asked for the file's other definitions only
    assert repo.neighbor_ids == ["sB"]
    assert [t["why"] for t in out.tests] == ["static_call", "test_map", "file_neighbor"]
    assert out.tests[0]["test_path"] == "src/tests/gtest_parts.cpp"
    assert out.tests[0]["hop"] == 2 and out.tests[0]["run_unknown"] is True
    assert out.tests[0]["links_to"] == ["DB::A::f"]
    assert out.tests[1]["run"] == "tests/clickhouse-test 01234_a"
    # a call chain links a test to f; nothing was measured
    assert out.untested == [] and out.unlinked == [] and out.obligations is True
    assert out.tests_total == 3 and out.counts_floor is True
    assert out.epistemic == "lower_bound" and "no_coverage" in out.causes


async def test_handler_files_shape_lists_unlinked_functions(intel) -> None:
    repo = _Repo()
    repo.symbols.append(_sym("cA", "DB::A", "src/A.cpp", 5, 70, kind="class"))
    repo.callers = {}  # no graph at all

    async def no_tests(org, ns, paths, *, limit=30, coverage=True):
        return []

    repo.test_map_for = no_tests  # type: ignore[method-assign]
    out = await _gate(intel, repo, files=["src/A.cpp"], depth=1)
    # a file given without hunks touches every function in it, and no class
    assert [t["qualified_name"] for t in out.touched_symbols] == ["DB::A::f", "DB::A::g"]
    assert out.tests == [] and out.untested == []
    assert [u["qualified_name"] for u in out.unlinked] == ["DB::A::f", "DB::A::g"]
    # the index cannot say, so nothing is asked for
    assert out.obligations is False and out.unlinked_total == 2


async def test_handler_requires_a_change(intel) -> None:
    from server.code.api.models_testing import CodeTestGateInput

    with patch.object(intel, "CodeRepo", return_value=_Repo()):
        with pytest.raises(ValidationError):
            await intel.handle_code_test_gate(CodeTestGateInput(org="o", namespace="n"))


async def test_a_test_only_the_parser_saw_credits_the_collapsed_definition(intel) -> None:
    """A definition both tiers hold arrives as its scip row carrying both ids (`tier_ids`);
    a test that calls it only through the parser-tier id still covers it."""
    repo = _Repo()
    repo.symbols = [{**_sym("sA", "DB::A::f", "src/A.cpp", 10, 20), "tier_ids": ["sA", "pA"]}]
    repo.callers = {"pA": [_edge("tT", "pA", "TEST_F(Parts, f)", "src/tests/gtest_parts.cpp")]}

    async def no_tests(org, ns, paths, *, limit=30, coverage=True):
        return []

    repo.test_map_for = no_tests  # type: ignore[method-assign]
    out = await _gate(intel, repo, diff=_DIFF, depth=1)
    assert [t["test_path"] for t in out.tests] == ["src/tests/gtest_parts.cpp"]
    assert out.unlinked == []


def _py_repo() -> _Repo:
    repo = _Repo()
    repo.symbols = [
        _sym("cW", "pkg.w::Widget", "pkg/w.py", 10, 40, kind="class"),
        _sym("mI", "pkg.w::Widget::__init__", "pkg/w.py", 14, 20),
        _sym("mR", "pkg.w::Widget::render", "pkg/w.py", 22, 40),
        _sym("fH", "pkg.w::helper", "pkg/w.py", 44, 50),
    ]
    repo.callers = {
        "cW": [_edge("t1", "cW", "tests.test_w::test_builds", "tests/test_w.py")],
        "fH": [_edge("t2", "fH", "tests.test_w::test_helper", "tests/test_w.py")],
    }

    async def no_tests(org, ns, paths, *, limit=30, coverage=True):
        return []

    repo.test_map_for = no_tests  # type: ignore[method-assign]
    return repo


def _one_line(path: str, line: int) -> str:
    return f"--- a/{path}\n+++ b/{path}\n@@ -{line} +{line} @@\n-old\n+new\n"


async def test_a_test_that_builds_the_object_links_to_its_constructor(intel) -> None:
    out = await _gate(intel, _py_repo(), diff=_one_line("pkg/w.py", 16))
    assert [t["qualified_name"] for t in out.touched_symbols] == ["pkg.w::Widget::__init__"]
    assert out.unlinked == []
    row = out.tests[0]
    assert (row["why"], row["via"], row["hop"]) == ("static_call", "constructor", 1)
    assert row["links_to"] == ["pkg.w::Widget::__init__"]
    assert row["evidence"] == "tests.test_w::test_builds reaches the change in 1 hop(s)"


async def test_a_nested_function_is_reached_through_the_function_it_is_defined_in(intel) -> None:
    """A closure has no caller of its own in a call graph: the tests that call the function
    it is defined in are its tests, and that function is not touched."""
    repo = _py_repo()
    repo.symbols.append(_sym("fN", "pkg.w::helper::inner", "pkg/w.py", 46, 48))
    out = await _gate(intel, repo, diff=_one_line("pkg/w.py", 47))
    assert [t["qualified_name"] for t in out.touched_symbols] == ["pkg.w::helper::inner"]
    row = out.tests[0]
    assert (row["why"], row["via"], row["hop"]) == ("static_call", "enclosing", 1)
    assert row["links_to"] == ["pkg.w::helper::inner"] and out.unlinked == []


async def test_a_line_of_a_class_body_touches_the_class_and_not_its_methods(intel) -> None:
    out = await _gate(intel, _py_repo(), diff=_one_line("pkg/w.py", 12))
    assert [t["qualified_name"] for t in out.touched_symbols] == ["pkg.w::Widget"]
    assert out.tests[0]["links_to"] == ["pkg.w::Widget"] and "via" not in out.tests[0]
    assert out.unlinked == []


async def test_a_method_edit_touches_the_method_only_and_a_neighbour_does_not_link_it(
    intel,
) -> None:
    repo = _py_repo()
    repo.neighbors = [{"path": "tests/test_w.py", "callees": 2}]
    out = await _gate(intel, repo, diff=_one_line("pkg/w.py", 30))
    assert [t["qualified_name"] for t in out.touched_symbols] == ["pkg.w::Widget::render"]
    assert [(t["test_path"], t["why"]) for t in out.tests] == [("tests/test_w.py", "file_neighbor")]
    # the file's test is named, and the method is still one the index links no test to
    assert [u["qualified_name"] for u in out.unlinked] == ["pkg.w::Widget::render"]
    assert out.obligations is True and out.untested == []


def _widget_repo() -> _Repo:
    """`pkg/widget.py`, whose `render` one test of another file calls."""
    repo = _py_repo()
    repo.symbols = [{**s, "path": "pkg/widget.py"} for s in repo.symbols]
    repo.callers = {"mR": [_edge("t1", "mR", "tests.test_views::test_page", "tests/test_views.py")]}
    return repo


async def test_the_gate_names_the_test_file_named_after_the_edited_module(intel) -> None:
    repo = _widget_repo()
    repo.named_paths = ["tests/test_widget.py", "tests/widget/test_draw.py"]
    out = await _gate(intel, repo, diff=_one_line("pkg/widget.py", 30))
    assert repo.named_stems == ["widget"]
    assert [(t["test_path"], t["why"], t.get("named_for", "")) for t in out.tests] == [
        ("tests/test_widget.py", "stem_partner", "pkg/widget.py"),
        ("tests/test_views.py", "static_call", ""),
    ]
    assert out.tests[0]["run"] == "pytest tests/test_widget.py"
    assert [t["must_run"] for t in out.tests] == [True, True] and out.must_run_total == 2
    # a name is about the file: the method is linked by the call chain alone
    assert out.unlinked == [] and out.tests_unnamed == 0
    # two files carry the name and neither shares more directories with the module
    repo.named_paths = ["tests/a/test_widget.py", "tests/b/test_widget.py"]
    out = await _gate(intel, repo, diff=_one_line("pkg/widget.py", 30))
    assert [t["test_path"] for t in out.tests] == ["tests/test_views.py"]


async def test_the_gate_counts_the_neighbours_it_does_not_name(intel, monkeypatch) -> None:
    monkeypatch.setattr(settings, "code_test_neighbor_rows", 13)
    repo = _widget_repo()
    repo.callers = {}
    repo.neighbors = [{"path": f"tests/test_n{i}.py", "callees": 1} for i in range(7)]
    out = await _gate(intel, repo, diff=_one_line("pkg/widget.py", 30))
    assert repo.neighbor_limit == 13
    assert (out.tests, out.tests_total, out.tests_unnamed) == ([], 0, 7)
    assert out.obligations is False and out.tests_capped is False
    assert [u["qualified_name"] for u in out.unlinked] == ["pkg.w::Widget::render"]


@pytest.mark.parametrize(
    ("hunk", "touched"),
    [
        ("@@ -43 +42,0 @@\n-@functools.cache\n", "pkg.w::helper"),  # removed
        ("@@ -43 +43 @@\n-@functools.cache\n+@functools.lru_cache\n", "pkg.w::helper"),
        ("@@ -21 +20,0 @@\n-    @property\n", "pkg.w::Widget::render"),  # not its class
    ],
)
async def test_a_python_decorator_the_diff_removes_is_a_line_of_the_definition_below_it(
    intel, hunk: str, touched: str
) -> None:
    """A decorator removed or replaced directly above a `def` is a line of that function,
    as one the diff adds is: it touches the function, a method rather than its class, and
    leaves no line in no definition."""
    out = await _gate(intel, _py_repo(), diff=f"--- a/pkg/w.py\n+++ b/pkg/w.py\n{hunk}")
    assert [t["qualified_name"] for t in out.touched_symbols] == [touched]
    assert "unmapped_changes" not in out.causes


async def test_a_module_level_line_touches_nothing_and_says_so(intel) -> None:
    repo = _py_repo()
    repo.neighbors = [{"path": "tests/test_w.py", "callees": 3}]
    out = await _gate(intel, repo, diff=_one_line("pkg/w.py", 42))
    assert out.touched_symbols == [] and out.unlinked == []
    assert "unmapped_changes" in out.causes and out.epistemic == "lower_bound"
    # the file's tests are still the nearest lead
    assert [t["why"] for t in out.tests] == ["file_neighbor"]
    assert sorted(repo.neighbor_ids) == ["cW", "fH", "mI", "mR"]


async def test_a_coverage_run_decides_untested_and_makes_the_answer_measured(intel) -> None:
    repo = _py_repo()
    repo.coverage_files = {
        "pkg/w.py": {"commit_sha": "c" * 40, "lines": "[[14, 20], [44, 50]]", "tests": 2}
    }
    repo.coverage_rows = [
        {
            "src_path": "pkg/w.py",
            "test_path": "tests/test_w.py",
            "confidence": 0.9,
            "evidence": '{"commit": "%s", "lines": [[44, 50]]}' % ("c" * 40),
        }
    ]
    diff = _one_line("pkg/w.py", 30) + "@@ -46 +46 @@\n-old\n+new\n"
    out = await _gate(intel, repo, diff=diff)
    assert [t["qualified_name"] for t in out.touched_symbols] == [
        "pkg.w::Widget::render",
        "pkg.w::helper",
    ]
    # render (22-40) was measured and no test executed it; helper was executed
    assert out.untested == [
        {
            "qualified_name": "pkg.w::Widget::render",
            "path": "pkg/w.py",
            "start_line": 22,
            "commit": "c" * 40,
        }
    ]
    assert out.unlinked == [] and out.obligations is True
    assert (out.epistemic, out.causes) == ("measured", [])
    assert out.tests[0]["why"] == "coverage" and out.tests[0]["links_to"] == ["pkg.w::helper"]


def _parser(row: dict[str, Any], **more: Any) -> dict[str, Any]:
    return {**row, "tier": "treesitter", **more}


async def test_a_definition_is_measured_on_the_body_a_tier_holds_at_the_runs_commit(intel) -> None:
    """The compiler tier may hold a definition as its declaration line only, and the two
    tiers may have been parsed at different commits. The run is read against the body the
    parser row holds at the run's commit, whichever row the changed line was matched in; a
    definition with no extent wider than a line is not measured."""
    repo = _py_repo()
    repo.symbols = [
        _sym("fH", "pkg.w::helper", "pkg/w.py", 44, 44),
        _parser(_sym("pH", "pkg.w::helper", "pkg/w.py", 44, 50)),
        _sym("fS", "pkg.w::stub", "pkg/w.py", 60, 60),
    ]
    # the body of helper ran (46-48), its declaration line did not; line 60 ran
    repo.coverage_files = {
        "pkg/w.py": {"commit_sha": "c" * 40, "lines": "[[46, 48], [60, 60]]", "tests": 1}
    }
    for parsed_at in ("c" * 40, "d" * 40):  # the compiler row, at the run's commit or not
        repo.symbols[0] = {**repo.symbols[0], "parsed_at": parsed_at}
        out = await _gate(intel, repo, diff=_one_line("pkg/w.py", 47))
        assert [(t["qualified_name"], t["tier"]) for t in out.touched_symbols] == [
            ("pkg.w::helper", "scip")
        ]
        assert out.untested == [] and out.epistemic == "measured"

    # the parser row is of another commit than the run: no body to read the run against
    repo.symbols[1] = {**repo.symbols[1], "parsed_at": "d" * 40}
    out = await _gate(intel, repo, diff=_one_line("pkg/w.py", 47))
    assert out.untested == [] and out.epistemic == "lower_bound"

    out = await _gate(intel, repo, diff=_one_line("pkg/w.py", 60))
    assert [t["qualified_name"] for t in out.touched_symbols] == ["pkg.w::stub"]
    assert out.untested == [] and out.epistemic == "lower_bound"
    assert "no_coverage" in out.causes


async def test_a_declaration_line_that_ran_is_not_the_body(intel) -> None:
    """A module first imported under a test has its `def` lines in that test's coverage.
    The body is the lines after the first: a definition whose first line alone ran is
    measured unexecuted, and the importing test is not one that executes it."""
    repo = _py_repo()
    repo.coverage_files = {
        "pkg/w.py": {"commit_sha": "c" * 40, "lines": "[[14, 14], [22, 22], [44, 46]]", "tests": 2}
    }
    evidence = '{"commit": "%s", "lines": [[14, 14], [22, 22], [44, 44]]}' % ("c" * 40)
    repo.coverage_rows = [
        {
            "src_path": "pkg/w.py",
            "test_path": "tests/test_imports.py",
            "confidence": 1.0,
            "evidence": evidence,
        }
    ]
    diff = _one_line("pkg/w.py", 30) + "@@ -46 +46 @@\n-old\n+new\n"
    out = await _gate(intel, repo, diff=diff)
    assert [u["qualified_name"] for u in out.untested] == ["pkg.w::Widget::render"]
    assert out.epistemic == "measured"
    # helper's body ran (45-46), and not under the test that ran its first line only
    assert [t["why"] for t in out.tests] == ["static_call"]


async def test_definitions_that_share_a_name_are_touched_and_measured_apart(intel) -> None:
    """A property's getter and setter carry one qualified name. The run executed the
    getter only: an edit to the setter touches the setter, which is measured unexecuted,
    and no test is said to have executed it."""
    repo = _py_repo()
    repo.symbols = [
        _sym("cW", "pkg.w::Widget", "pkg/w.py", 10, 40, kind="class"),
        _parser(_sym("pG", "pkg.w::Widget::size", "pkg/w.py", 12, 14)),
        _parser(_sym("pS", "pkg.w::Widget::size", "pkg/w.py", 17, 20)),
        _sym("sG", "pkg.w::Widget::size", "pkg/w.py", 12, 12),
        _sym("sS", "pkg.w::Widget::size", "pkg/w.py", 17, 17),
    ]
    repo.callers = {"pG": [_edge("t1", "pG", "tests.test_w::test_size", "tests/test_w.py")]}
    repo.coverage_files = {"pkg/w.py": {"commit_sha": "c" * 40, "lines": "[[12, 14]]", "tests": 1}}
    repo.coverage_rows = [
        {
            "src_path": "pkg/w.py",
            "test_path": "tests/test_w.py",
            "confidence": 0.9,
            "evidence": '{"commit": "%s", "lines": [[12, 14]]}' % ("c" * 40),
        }
    ]
    out = await _gate(intel, repo, diff=_one_line("pkg/w.py", 19))
    assert [(t["qualified_name"], t["start_line"]) for t in out.touched_symbols] == [
        ("pkg.w::Widget::size", 17)
    ]
    assert [u["start_line"] for u in out.untested] == [17]
    assert out.tests == [] and out.epistemic == "measured"

    out = await _gate(intel, repo, diff=_one_line("pkg/w.py", 13))
    assert [t["start_line"] for t in out.touched_symbols] == [12]
    assert out.untested == []
    row = out.tests[0]
    assert (row["why"], row["hop"], row["confidence"]) == ("coverage", 1, 0.9)
    assert row["evidence"].endswith("; tests.test_w::test_size reaches the change in 1 hop(s)")

    # a file given without hunks touches both, each measured on its own body
    out = await _gate(intel, repo, files=["pkg/w.py"])
    assert [t["start_line"] for t in out.touched_symbols] == [12, 17]
    assert [u["start_line"] for u in out.untested] == [17]


async def test_a_cut_coverage_read_is_a_cause_and_a_test_only_change_has_none(intel) -> None:
    repo = _py_repo()
    repo.coverage_files = {"pkg/w.py": {"commit_sha": "c" * 40, "lines": "[[1, 99]]", "tests": 2}}
    repo.coverage_rows = [
        {
            "src_path": "pkg/w.py",
            "test_path": f"tests/test_{i}.py",
            "confidence": 0.5,
            "evidence": '{"commit": "%s", "lines": [[45, 46]]}' % ("c" * 40),
        }
        for i in range(3)
    ]
    out = await _gate(intel, repo, diff=_one_line("pkg/w.py", 46))
    assert out.epistemic == "measured" and out.causes == []
    assert [t["why"] for t in out.tests].count("coverage") == 3
    # the read returned as many rows as it asks for: more may exist
    repo.coverage_limit = 2
    out = await _gate(intel, repo, diff=_one_line("pkg/w.py", 46))
    assert out.causes == ["truncated"]
    assert [t["why"] for t in out.tests].count("coverage") == 2
    # a file the compiler tier skipped may hold a caller the static links miss
    repo.marks = {"pkg/skipped.py"}
    out = await _gate(intel, repo, diff=_one_line("pkg/w.py", 46))
    assert out.causes == ["scip_stale_files", "truncated"]
    repo.marks = set()

    # a change of test files only touches no source definition: never `measured`, no cause
    out = await _gate(intel, repo, files=["tests/test_w.py"])
    assert [t["why"] for t in out.tests] == ["changed_test"]
    assert (out.epistemic, out.causes) == ("lower_bound", [])


async def test_a_stale_changed_source_file_is_a_gate_cause(intel) -> None:
    repo = _py_repo()
    repo.coverage_files = {"pkg/w.py": {"commit_sha": "c" * 40, "lines": "[[1, 99]]", "tests": 1}}
    repo.stale_paths = {"pkg/w.py"}
    out = await _gate(intel, repo, diff=_one_line("pkg/w.py", 46))
    assert out.epistemic == "measured"
    assert out.causes == ["scip_stale_files"]


async def test_measured_needs_every_changed_source_file_to_touch_a_definition(intel) -> None:
    """A coverage run settled every definition of one file; the other changed file holds
    no definition the index knows, so the change was not measured as a whole."""
    repo = _py_repo()
    repo.coverage_files = {"pkg/w.py": {"commit_sha": "c" * 40, "lines": "[[1, 99]]", "tests": 2}}
    out = await _gate(intel, repo, files=["pkg/w.py"])
    assert out.epistemic == "measured" and out.untested == []
    out = await _gate(intel, repo, files=["pkg/w.py", "pkg/script.py"])
    # the index holds nothing of the second file, which is the graph's own cause too
    assert out.epistemic == "lower_bound"
    assert out.causes == ["external_calls", "unmapped_changes"]


async def test_a_neighbour_counts_a_definition_both_tiers_hold_once(intel) -> None:
    repo = _py_repo()
    repo.symbols[3] = {**repo.symbols[3], "tier_ids": ["fH", "pH"]}
    await _gate(intel, repo, diff=_one_line("pkg/w.py", 30))
    # every id of a definition stands for that definition, in path and line order
    assert repo.neighbor_definitions == {"cW": "cW", "mI": "mI", "fH": "fH", "pH": "fH"}


async def test_a_coverage_run_of_another_revision_measures_nothing(intel) -> None:
    repo = _py_repo()
    repo.coverage_files = {"pkg/w.py": {"commit_sha": "d" * 40, "lines": "[]", "tests": 2}}
    out = await _gate(intel, repo, diff=_one_line("pkg/w.py", 30))
    assert out.untested == []
    assert [u["qualified_name"] for u in out.unlinked] == ["pkg.w::Widget::render"]
    assert out.epistemic == "lower_bound" and "no_coverage" in out.causes


# ---- the same links for a definition asked by name --------------------------------


async def test_a_definition_asked_by_name_has_the_links_of_a_diff_that_edits_it(intel) -> None:
    from server.code.app.symbol.test_links import definition_gate

    repo = _Repo()
    repo.neighbors = [{"path": "src/tests/gtest_g.cpp", "callees": 1}]
    out = await _gate(intel, repo, diff=_DIFF, depth=2)
    # the row as a name lookup resolves it: the gate's rows, order and status
    by_name = await definition_gate(repo, "o", "n", [dict(repo.symbols[0])], depth=2, limit=30)
    assert by_name.tests == out.tests and len(out.tests) == 3
    assert by_name.unlinked == out.unlinked == []
    assert by_name.states == {"sA": "linked"}
    # the walk seeded the definition and the neighbours its file's other definitions
    assert repo.neighbor_ids == ["sB"]
    # a definition in a test file has no test links: nothing is read
    in_test = _sym("tT", "TEST_F(Parts, x)", "src/tests/gtest_parts.cpp", 1, 9)
    empty = await definition_gate(repo, "o", "n", [in_test], depth=2, limit=30)
    assert empty.tests == [] and empty.states == {}


def _row(repo: Any, sid: str) -> dict[str, Any]:
    return next(dict(s) for s in repo.symbols if s["symbol_id"] == sid)


async def test_a_node_keeps_the_chain_of_calls_that_links_it_to_a_definition(intel) -> None:
    """Every node of the walk is a link; `call_hop` and `call_via` are on the ones a chain
    of calls alone links, with what the chain ends at."""
    from server.code.app.symbol.test_links import definition_links

    def test(sid: str, to: str, name: str, kind: str = "calls") -> dict[str, Any]:
        return _edge(sid, to, f"tests.test_w::{name}", "tests/test_w.py", kind=kind)

    repo = _py_repo()
    repo.symbols.append(_sym("fN", "pkg.w::helper::inner", "pkg/w.py", 46, 48))
    repo.callers = {
        "cW": [test("t1", "cW", "test_builds"), test("cS", "cW", "Sub", "inherits")],
        "cS": [test("t3", "cS", "test_builds_sub")],
        "fH": [test("t2", "fH", "test_helper")],
        "mR": [
            test("tO", "mR", "Fake::render", "overrides"),
            test("tB", "mR", "Both::render", "overrides"),
            test("tC", "mR", "Calls::render", "overrides"),
            test("tC", "mR", "Calls::render"),
            test("tR", "mR", "test_reads_render", "reads"),
            test("tW", "mR", "test_writes_render", "writes"),
            test("tF", "mR", "test_takes_render", "fixture_use"),
            _edge("fP", "mR", "pkg.w::page", "pkg/w.py"),
        ],
        "tO": [test("t4", "tO", "test_fake")],
        "fP": [test("tB", "fP", "Both::render")],
        "tF": [test("tU", "tF", "test_uses_fixture", "fixture_use")],
    }

    async def chains(sid: str) -> dict[str, tuple[int, int | None, str | None, bool]]:
        _, _, links = await definition_links(repo, "o", "n", [_row(repo, sid)], depth=2)
        return {
            k: (n["hop"], n.get("call_hop"), n.get("call_via"), bool(n.get("direct")))
            for k, n in links.impacted.items()
        }

    # a constructor: the test that builds the class, and the one that builds a subclass,
    # which itself is no call
    assert await chains("mI") == {
        "t1": (1, 1, "constructor", True),
        "cS": (1, None, None, False),
        "t3": (2, 2, "constructor", False),
    }
    # a nested function: the chain ends at the function it is defined in
    assert await chains("fN") == {"t2": (1, 1, "enclosing", False)}
    # an override carries no chain, and neither does a caller of the override; a node an
    # override reached first keeps the chain a later hop finds, and a call at the same hop.
    # `direct` is on a node whose own edge uses a touched definition: a call or a read of
    # it, not an override of it nor a call of the override
    assert await chains("mR") == {
        "tO": (1, None, None, False),
        "tB": (1, 2, "", False),
        "tC": (1, 1, "", True),
        "tR": (1, None, None, True),
        "tW": (1, None, None, True),
        "tF": (1, 1, "fixture", True),
        "fP": (1, 1, "", True),
        "t4": (2, None, None, False),
        "tU": (2, 2, "fixture", False),
    }
    # `callees` names the reached nodes a node calls or takes as a fixture, at every hop,
    # and none it overrides or calls itself
    repo.callers["tU"] = [
        test("tV", "tU", "test_deep", "fixture_use"),
        test("tU", "tU", "test_uses_fixture"),
    ]
    _, _, links = await definition_links(repo, "o", "n", [_row(repo, "mR")], depth=3)
    callees = {k: n["callees"] for k, n in links.impacted.items() if "callees" in n}
    assert callees == {"tB": ["fP"], "t4": ["tO"], "tU": ["tF"], "tV": ["tU"]}
    # a test that calls the enclosing function first and a touched definition itself next
    # uses the change: it is `direct` and drops the `enclosing` via its first edge gave it
    repo.callers["fH"].append(test("tE", "fH", "test_both"))
    repo.callers["mR"] = [test("tE", "mR", "test_both")]
    rows = [_row(repo, sid) for sid in ("fN", "mR")]
    edges = repo.edges_for_symbols

    async def enclosing_first(org, ns, ids, **kw):
        return list(reversed(await edges(org, ns, ids, **kw)))

    repo.edges_for_symbols = enclosing_first
    _, _, links = await definition_links(repo, "o", "n", rows, depth=1)
    node = links.impacted["tE"]
    assert node.get("direct") is True and "via" not in node and node["call_via"] == ""


async def test_edit_context_names_the_gates_tests_and_state_for_a_definition(intel) -> None:
    from server.code.app.symbol.symbol import _test_links

    repo = _Repo()
    linked = await _test_links(repo, "o", "n", dict(repo.symbols[0]))
    assert linked == {
        "tests": [
            {
                "test_path": "src/tests/gtest_parts.cpp",
                "why": "static_call",
                "evidence": "TEST_F(Parts, x) reaches the change in 2 hop(s)",
                "hop": 2,
            },
            {
                "test_path": "tests/queries/0_stateless/01234_a.sql",
                "why": "test_map",
                "evidence": "test map, confidence 0.80",
                "run": "tests/clickhouse-test 01234_a",
            },
        ],
        "test_link_state": "linked",
    }
    # g has no caller: the file-level row is still named, and the state says what it is
    unlinked = await _test_links(repo, "o", "n", dict(repo.symbols[1]))
    assert unlinked["test_link_state"] == "unlinked"
    assert [t["why"] for t in unlinked["tests"]] == ["test_map"]
    # a coverage run that measured g unexecuted outranks the graph
    repo.coverage_files = {"src/A.cpp": {"commit_sha": "c" * 40, "lines": "[[10, 20]]"}}
    measured = await _test_links(repo, "o", "n", dict(repo.symbols[1]))
    assert measured["test_link_state"] == "unexecuted"
    in_test = _sym("tT", "TEST_F(Parts, x)", "src/tests/gtest_parts.cpp", 1, 9)
    assert await _test_links(repo, "o", "n", in_test) == {}


async def test_impact_lists_the_gates_tests_for_the_same_diff(intel, monkeypatch) -> None:
    from server.code.api.models_symbol import CodeImpactInput
    from server.code.app.symbol import impact

    class Repo(_Repo):
        async def pr_history_for(self, org, ns, *, paths, limit):
            return []

        async def reviewers_by_pr(self, org, ns, pr_numbers):
            return {}

        async def top_reviewers(self, org, ns, *, days=180, limit=6):
            return []

    repo = Repo()
    repo.neighbors = [{"path": "src/tests/gtest_g.cpp", "callees": 1}]
    gate = await _gate(intel, repo, diff=_DIFF, depth=2)
    monkeypatch.setattr(impact, "schedule_code_trace", lambda **kw: None)
    with patch.object(impact, "CodeRepo", return_value=repo):
        out = await impact.handle_code_impact(
            CodeImpactInput(org="o", namespace="n", diff=_DIFF, depth=2)
        )
    assert out.impacted_tests == gate.tests
    assert [t["why"] for t in out.impacted_tests] == ["static_call", "test_map", "file_neighbor"]
    # the score still counts the test map's rows only
    assert out.blast_radius_score == round(len(out.impacted_symbols) / 50.0 + 1 / 40.0, 3)
    # A diff that edits a test helper too: the helper's file is a row of its own, and the
    # test that calls the helper is in the radius and not among the tests, as in the gate.
    repo.symbols.append(_sym("tH", "make_parts", "src/tests/helpers.cpp", 1, 9))
    repo.callers["tH"] = [_edge("tO", "tH", "TEST_F(Other, y)", "src/tests/gtest_other.cpp")]
    both = _DIFF + _one_line("src/tests/helpers.cpp", 3)
    gate = await _gate(intel, repo, diff=both, depth=2)
    with patch.object(impact, "CodeRepo", return_value=repo):
        out = await impact.handle_code_impact(
            CodeImpactInput(org="o", namespace="n", diff=both, depth=2)
        )
    assert out.impacted_tests == gate.tests
    assert [t["why"] for t in out.impacted_tests][0] == "changed_test"
    assert "src/tests/gtest_other.cpp" not in [t["test_path"] for t in out.impacted_tests]
    assert "TEST_F(Other, y)" in [s["qualified_name"] for s in out.impacted_symbols]
