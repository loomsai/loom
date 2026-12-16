"""code.edit_context with a `diff`: each run of changed lines is named `path:line` on the
diff's old side and read as one batch of `names`, eight at a time; the first
`code_edit_context_diff_reads` definitions are answered and the ones past them listed, each
by its first run."""

from __future__ import annotations

import asyncio
import random
import time

import pytest

from server.code.api.models_symbol import DIFF_NAMES_LISTED
from server.code.app.index.ingest_parse import detect_lang, is_lane
from server.code.app.symbol.diff import changed_line_names
from server.code.domain.index import repos
from server.core.errors import BackendUnavailableError, ValidationError
from server.observability.budget_shape import current_budget_shape
from server.settings import settings
from tests.unit.code_edit_fakes import GET_IN_X, EditRepo, code_plane_on, edit_row, run_edit_context
from tests.unit.code_fixtures import repo_config


def _changed(path: str) -> str:
    """A diff that rewrites line 3 of `path`."""
    return f"--- a/{path}\n+++ b/{path}\n@@ -3 +3 @@\n-x\n+y\n"


def _read(out) -> list[str]:
    """The names a diff's answer read, then the ones it listed to send next."""
    return [t.name for t in out.edit_targets] + out.names_not_read


@pytest.fixture(autouse=True)
def _intel_on(monkeypatch):
    code_plane_on(monkeypatch)


DIFF = """\
diff --git a/pkg/a/x.py b/pkg/a/x.py
--- a/pkg/a/x.py
+++ b/pkg/a/x.py
@@ -0,0 +1,1 @@
+import os
@@ -11,3 +12,3 @@ class Reader:
     def get(self):
-        return self.a
+        return self.b
     # end
@@ -31,2 +32,3 @@ def close_reader():
     pass
+    log()
     return
diff --git a/gone.py b/gone.py
deleted file mode 100644
--- a/gone.py
+++ /dev/null
@@ -1,2 +0,0 @@
-x = 1
-y = 2
"""


def test_each_run_of_changed_lines_is_named_on_the_old_side() -> None:
    # a rewrite names its first old line, an addition the old line it follows (line 1 at
    # the top); a deleted file names none
    assert changed_line_names(DIFF) == ["pkg/a/x.py:1", "pkg/a/x.py:12", "pkg/a/x.py:31"]


def test_a_zero_context_diff_sent_as_headers_names_its_ranges() -> None:
    headers = "--- a/src/f.cc\n+++ b/src/f.cc\n@@ -40,2 +40,3 @@\n@@ -90,0 +92,4 @@\n"
    assert changed_line_names(headers) == ["src/f.cc:40", "src/f.cc:90"]


def test_two_runs_of_a_hunk_are_two_names_and_a_rename_names_the_old_path() -> None:
    # the lines are the old side's, and so is the path that holds them
    diff = (
        "--- a/old/x.py\n+++ b/new/x.py\n@@ -5,3 +5,3 @@\n-a\n+b\n c\n-d\n+e\n"
        "--- a/y.py\n+++ b/y.py\n@@ -5,1 +5,1 @@\n-a\n+b\n"
    )
    assert changed_line_names(diff) == ["old/x.py:5", "old/x.py:7", "y.py:5"]


def test_a_run_of_decorators_names_the_definition_it_decorates() -> None:
    # old line 9 ends `f`, line 10 is `def g():`; the decorator added between is `g`'s
    diff = "--- a/m.py\n+++ b/m.py\n@@ -9,0 +10 @@\n+@cache\n@@ -20,0 +22 @@\n+    x = 1\n"
    assert changed_line_names(diff) == ["m.py:10", "m.py:20"]
    top = "--- a/m.py\n+++ b/m.py\n@@ -0,0 +1 @@\n+@cache\n"
    assert changed_line_names(top) == ["m.py:1"]


def test_a_changed_decorator_names_the_definition_below_it() -> None:
    # rewritten on old line 10, `def test_a(x):` on line 11 where the parser's extent starts
    rewritten = (
        "--- a/m.py\n+++ b/m.py\n@@ -10,2 +10,2 @@\n"
        '-@pytest.mark.parametrize("x", [1])\n+@pytest.mark.parametrize("x", [1, 2])\n'
        " def test_a(x):\n"
    )
    assert changed_line_names(rewritten) == ["m.py:11"]
    # added above an existing decorator on line 10, its `def` on line 11
    above = (
        "--- a/m.py\n+++ b/m.py\n@@ -9,3 +9,4 @@\n x = 1\n+@pytest.mark.slow\n"
        ' @pytest.mark.parametrize("x", [1])\n def test_a(x):\n'
    )
    assert changed_line_names(above) == ["m.py:11"]


def test_a_multi_line_decorator_call_names_the_definition_below_it() -> None:
    # `@pytest.mark.parametrize(` on old line 10, its call to line 13, `def test_a` on 14
    call = (
        "--- a/m.py\n+++ b/m.py\n@@ -10,5 +10,5 @@\n @pytest.mark.parametrize(\n"
        '     "x",\n-    [1],\n+    [1, 2],\n )\n def test_a(x):\n'
    )
    assert changed_line_names(call) == ["m.py:14"]


def test_a_bracket_in_a_decorator_string_keeps_the_definition_below() -> None:
    # line 10's string leaves a bracket open; the `def` the run rewrites is line 11
    diff = (
        "--- a/t.py\n+++ b/t.py\n@@ -10,4 +10,4 @@\n"
        ' @pytest.mark.parametrize("s", ["f("])\n-def test_a(s):\n+def test_b(s):\n'
        "     assert s\n x = 1\n"
    )
    assert changed_line_names(diff) == ["t.py:11"]


def test_a_long_decorator_run_is_walked_once() -> None:
    # 40,000 `@` lines ending in no definition: linear, and each run names its first line
    diff = "--- a/m.py\n+++ b/m.py\n@@ -1,40000 +0,0 @@\n" + "-@a\n" * 39999 + "-x\n"
    started = time.perf_counter()
    assert changed_line_names(diff) == ["m.py:1"]
    assert time.perf_counter() - started < 5


def test_headers_only_hunks_stop_at_the_next_files_headers() -> None:
    # hunks sent without their lines: the next `--- `/`+++ ` pair starts a file, as the
    # shared parser reads it, so an added file names no line and a rename its old path
    added = (
        "--- a/f.py\n+++ b/f.py\n@@ -40,2 +40,3 @@\n--- /dev/null\n+++ b/new.py\n@@ -0,0 +1,4 @@\n"
    )
    assert changed_line_names(added) == ["f.py:40"]
    renamed = "--- a/f.py\n+++ b/f.py\n@@ -40,2 +40,3 @@\n--- a/old.py\n+++ b/new.py\n@@ -5 +5 @@\n"
    assert changed_line_names(renamed) == ["f.py:40", "old.py:5"]


def test_a_file_the_diff_adds_names_no_line() -> None:
    added = "--- /dev/null\n+++ b/new.py\n@@ -0,0 +1,2 @@\n+a\n+b\n"
    assert changed_line_names(added + "--- a/y.py\n+++ b/y.py\n@@ -3 +3 @@\n-a\n+b\n") == ["y.py:3"]


def test_a_copy_names_no_line_of_its_source() -> None:
    # `git diff -C`: the `--- ` path is the unchanged file the copy was made from
    copy = (
        "diff --git a/orig.py b/new.py\nsimilarity index 90%\ncopy from orig.py\n"
        "copy to new.py\n--- a/orig.py\n+++ b/new.py\n@@ -3 +3 @@\n-a\n+b\n"
    )
    after = "diff --git a/y.py b/y.py\n--- a/y.py\n+++ b/y.py\n@@ -3 +3 @@\n-a\n+b\n"
    assert changed_line_names(copy + after) == ["y.py:3"]


def test_the_diff_reads_its_changed_lines_as_names() -> None:
    span = {"start_line": 30, "end_line": 40}
    close = {**edit_row("close", "pkg.a.x::close_reader", "pkg/a/x.py"), **span}
    out = run_edit_context(EditRepo([GET_IN_X, close]), diff=DIFF)
    assert [(t.name, t.status) for t in out.edit_targets] == [
        ("pkg/a/x.py:1", "not_found"),
        ("pkg/a/x.py:12", "resolved"),
        ("pkg/a/x.py:31", "resolved"),
    ]
    assert [d.unit_id for d in out.definitions] == ["get-x", "close"]
    assert out.names_not_read == [] and "names_not_read" not in out.model_dump()
    assert "names_not_listed" not in out.model_dump()


def test_a_diffs_runs_are_read_in_one_call_eight_at_a_time(monkeypatch) -> None:
    """Twenty runs are read in one call, never more than eight reads at once."""
    from server.code.app.symbol import symbol

    reading = peak = 0
    read = symbol._edit_context_for_target

    async def counted(*args, **kwargs):
        nonlocal reading, peak
        reading += 1
        peak = max(peak, reading)
        try:
            await asyncio.sleep(0.01)
            return await read(*args, **kwargs)
        finally:
            reading -= 1

    monkeypatch.setattr(symbol, "_edit_context_for_target", counted)
    rows = [
        {**edit_row(f"f{n}", f"pkg.a.x::f{n}", "pkg/a/x.py"), "start_line": n, "end_line": n}
        for n in range(1, 41, 2)
    ]
    hunks = "".join(f"@@ -{n},1 +{n},1 @@\n-a\n+b\n" for n in range(1, 41, 2))
    shapes: list[str] = []
    out = run_edit_context(
        EditRepo(rows),
        after=lambda: shapes.append(current_budget_shape()),
        diff=f"--- a/pkg/a/x.py\n+++ b/pkg/a/x.py\n{hunks}",
    )
    assert [t.name for t in out.edit_targets] == [f"pkg/a/x.py:{n}" for n in range(1, 41, 2)]
    assert all(t.status == "resolved" for t in out.edit_targets) and len(out.definitions) == 20
    assert not out.names_not_read and peak == 8
    assert shapes == ["diff_batch"]  # more than one round of eight reads


@pytest.mark.parametrize(
    ("runs", "shape"), [(1, "named_batch"), (8, "named_batch"), (9, "diff_batch")]
)
def test_a_diff_past_eight_runs_is_priced_as_a_diff_batch(runs: int, shape: str) -> None:
    rows = [
        {**edit_row(f"f{n}", f"pkg.a.x::f{n}", "pkg/a/x.py"), "start_line": n, "end_line": n}
        for n in range(1, 2 * runs, 2)
    ]
    hunks = "".join(f"@@ -{n},1 +{n},1 @@\n-a\n+b\n" for n in range(1, 2 * runs, 2))
    shapes: list[str] = []
    out = run_edit_context(
        EditRepo(rows),
        after=lambda: shapes.append(current_budget_shape()),
        diff=f"--- a/pkg/a/x.py\n+++ b/pkg/a/x.py\n{hunks}",
    )
    assert len(out.edit_targets) == runs and shapes == [shape]


def test_a_diff_over_many_files_reads_at_most_eight_files_at_once() -> None:
    """The definitions of a diff's files are read one file per statement, at most eight
    statements at a time."""

    class Counted(EditRepo):
        reading = peak = 0

        async def functions_for_paths(self, org, ns, paths, **kw):
            Counted.reading += 1
            Counted.peak = max(Counted.peak, Counted.reading)
            try:
                await asyncio.sleep(0.01)
                return await super().functions_for_paths(org, ns, paths, **kw)
            finally:
                Counted.reading -= 1

    rows = [
        {**edit_row("f", f"pkg.m{n}::f", f"pkg/m{n}.py"), "start_line": 1, "end_line": 3}
        for n in range(20)
    ]
    diff = "".join(
        f"--- a/pkg/m{n}.py\n+++ b/pkg/m{n}.py\n@@ -2,1 +2,1 @@\n-a\n+b\n" for n in range(20)
    )
    out = run_edit_context(Counted(rows), diff=diff)
    assert all(t.status == "resolved" for t in out.edit_targets) and len(out.edit_targets) == 20
    assert Counted.peak == 8


def _definitions(count: int) -> list[dict]:
    """`count` definitions in pkg/a/x.py, the n-th on lines 10n to 10n+5."""
    return [
        edit_row(f"f{n}", f"pkg.a.x::f{n}", "pkg/a/x.py", start_line=10 * n, end_line=10 * n + 5)
        for n in range(1, count + 1)
    ]


def _runs(lines: list[int]) -> str:
    """A diff of pkg/a/x.py rewriting each of `lines`, one hunk each."""
    hunks = "".join(f"@@ -{n},1 +{n},1 @@\n-a\n+b\n" for n in lines)
    return f"--- a/pkg/a/x.py\n+++ b/pkg/a/x.py\n{hunks}"


def test_definitions_past_the_read_bound_are_listed_one_name_each(monkeypatch) -> None:
    """The bound counts definitions, not runs: a definition is answered, or past the bound
    listed, once, by its first run, wherever its other runs fall."""
    monkeypatch.setattr(settings, "code_edit_context_diff_reads", 8)
    first = [10 * n + 1 for n in range(1, 13)]  # one run in each of twelve definitions
    late = [12, 122, 13]  # f1 again, f12 again, f1 a third time
    repo = EditRepo(_definitions(12))
    out = run_edit_context(repo, diff=_runs(first + late))
    read = [f"pkg/a/x.py:{n}" for n in first[:8]]
    assert [t.name for t in out.edit_targets] == read
    assert all(t.status == "resolved" for t in out.edit_targets)
    assert [d.unit_id for d in out.definitions] == [f"f{n}" for n in range(1, 9)]
    assert out.names_not_read == [f"pkg/a/x.py:{n}" for n in first[8:]]
    assert not out.names_not_listed
    assert sorted(repo.bodies) == sorted(f"f{n}" for n in range(1, 9))
    # the batch's trace names only the runs it answered
    (trace,) = [t for t in repo.traces if t["route"] == "edit_context_diff_batch"]
    assert trace["query"] == "\n".join(read)
    assert (trace["args"]["read_n"], trace["args"]["unread_n"]) == (8, 4)


def test_a_run_in_a_nested_function_takes_a_place_of_its_own(monkeypatch) -> None:
    """A run in a lambda reads it with the function around it, a read apart from that
    function's own: with runs in both ahead of seven other definitions, the lambda's read
    takes a place under a bound of eight and the last definition is listed."""
    monkeypatch.setattr(settings, "code_edit_context_diff_reads", 8)
    outer = edit_row("F", "pkg.a.x::F", "pkg/a/x.py", start_line=10, end_line=50)
    inner = edit_row("F-lambda", "pkg.a.x::F::<lambda>", "pkg/a/x.py", start_line=20, end_line=25)
    others = [
        edit_row(
            f"g{n}", f"pkg.a.x::g{n}", "pkg/a/x.py", start_line=100 + 10 * n, end_line=105 + 10 * n
        )
        for n in range(1, 8)
    ]
    lines = [11, 21] + [row["start_line"] + 1 for row in others]
    out = run_edit_context(EditRepo([outer, inner, *others]), diff=_runs(lines))
    names = [f"pkg/a/x.py:{n}" for n in lines]
    assert [t.name for t in out.edit_targets] == names[:8]
    assert all(t.status == "resolved" for t in out.edit_targets)
    assert out.names_not_read == names[8:] == ["pkg/a/x.py:171"]


def test_thousands_of_runs_in_a_few_definitions_answer_each_once(monkeypatch) -> None:
    """A reformat: 6,000 one-line runs in three definitions. One call reads the three and
    answers each by its first run, so the answer's size follows the definitions, not the
    runs, and no run is listed."""
    monkeypatch.setattr(settings, "code_edit_context_diff_reads", 8)
    rows = [
        edit_row(
            f"f{n}",
            f"pkg.a.x::f{n}",
            "pkg/a/x.py",
            start_line=6000 * n + 1,
            end_line=6000 * n + 6000,
        )
        for n in range(3)
    ]
    lines = list(range(1, 18000, 3))
    hunks = "".join(f"@@ -{n} +{n} @@\n-a\n+b\n" for n in lines)
    out = run_edit_context(EditRepo(rows), diff=f"--- a/pkg/a/x.py\n+++ b/pkg/a/x.py\n{hunks}")
    firsts = [next(line for line in lines if line > 6000 * n) for n in range(3)]
    assert [t.name for t in out.edit_targets] == [f"pkg/a/x.py:{n}" for n in firsts]
    assert all(t.status == "resolved" for t in out.edit_targets)
    assert [d.unit_id for d in out.definitions] == ["f0", "f1", "f2"]
    assert not out.names_not_read and not out.names_not_listed
    assert len(out.model_dump_json()) < 5_000


@pytest.mark.parametrize("seed", range(20))
def test_a_files_lines_are_placed_as_each_line_alone_is(seed: int) -> None:
    """One sort of a file's rows places all its lines, nested and tied spans included, as
    a scan of every row for each line does."""
    from server.code.app.symbol.resolve import _containing, definitions_at_lines

    rng = random.Random(seed)
    rows = []
    for n in range(rng.randrange(1, 60)):
        start = rng.randrange(1, 300)
        end = start + rng.choice([0, 0, 3, 3, 40])  # ties in span length on purpose
        rows.append(edit_row(f"f{n}", f"m::f{n}", "m.cc", start_line=start, end_line=end))
    lines = rng.sample(range(1, 400), 50)
    placed = definitions_at_lines(rows, lines)
    assert placed == {line: _containing(rows, line)[:2] for line in lines}


def test_runs_in_no_definition_are_answered_from_their_files_read(monkeypatch) -> None:
    """Runs outside every definition take none of the definitions' bound: the first eight
    are answered `not_found` with the definitions near their line, from the one read of
    their file, and the runs past them, which sent back would answer only as these do, are
    counted in `names_not_listed`."""
    monkeypatch.setattr(settings, "code_edit_context_diff_reads", 8)
    outside = list(range(100, 140))  # past every definition below
    inside = [10 * n + 1 for n in range(1, 9)]
    repo = EditRepo(_definitions(8))
    out = run_edit_context(repo, diff=_runs(outside + inside))
    by_name = {t.name: t for t in out.edit_targets}
    assert [by_name[f"pkg/a/x.py:{n}"].status for n in inside] == ["resolved"] * 8
    assert [by_name[f"pkg/a/x.py:{n}"].status for n in outside[:8]] == ["not_found"] * 8
    assert by_name["pkg/a/x.py:100"].candidates[0]["qualified_name"] == "pkg.a.x::f8"
    assert not out.names_not_read and out.names_not_listed == len(outside) - 8
    # one read places every run, and each definition reads its test links once
    assert repo.file_reads.count("pkg/a/x.py") == 1 + 8 and len(out.definitions) == 8


def test_a_diff_reads_at_most_the_bound_of_files_and_of_definitions(monkeypatch) -> None:
    """The worst case for a bound of eight: forty files, each with a run in no definition
    and a run in a definition of its own. The call reads the definitions of the first eight
    files once each and the bodies of their eight definitions, answers their line-1 runs
    `not_found` with candidates, and lists every other run."""
    monkeypatch.setattr(settings, "code_edit_context_diff_reads", 8)
    rows = [edit_row(f"f{n}", f"pkg.m{n}::f{n}", f"pkg/m{n}.py") for n in range(40)]
    diff = "".join(
        f"--- a/pkg/m{n}.py\n+++ b/pkg/m{n}.py\n@@ -1 +1 @@\n-a\n+b\n@@ -12 +12 @@\n-a\n+b\n"
        for n in range(40)
    )
    repo = EditRepo(rows)
    out = run_edit_context(repo, diff=diff)
    # one read of each file taken, and each definition reads its test links once
    assert sorted(repo.file_reads) == sorted(2 * [f"pkg/m{n}.py" for n in range(8)])
    assert sorted(repo.bodies) == sorted(f"f{n}" for n in range(8))
    by_name = {t.name: t for t in out.edit_targets}
    assert len(by_name) == 16
    assert [by_name[f"pkg/m{n}.py:12"].status for n in range(8)] == ["resolved"] * 8
    for n in range(8):
        outside = by_name[f"pkg/m{n}.py:1"]
        assert outside.status == "not_found"
        assert [c["qualified_name"] for c in outside.candidates] == [f"pkg.m{n}::f{n}"]
    assert out.names_not_read == [f"pkg/m{n}.py:{line}" for n in range(8, 40) for line in (1, 12)]


def test_a_token_budget_ends_the_answer_at_the_first_read_past_it(monkeypatch) -> None:
    """A diff's `token_budget` answers its definitions in the diff's order while their
    tokens fit, and lists the read past it, then every later one, in `names_not_read`."""
    from server.code.domain.units import estimate_unit_tokens

    monkeypatch.setattr(settings, "code_edit_context_diff_reads", 8)
    lines = [10 * n + 1 for n in range(1, 11)]
    names = [f"pkg/a/x.py:{n}" for n in lines]
    whole = run_edit_context(EditRepo(_definitions(10)), diff=_runs(lines))
    sizes = [estimate_unit_tokens(d) for d in whole.definitions]
    budget = sum(sizes[:3]) + sizes[3] // 2
    repo = EditRepo(_definitions(10))
    out = run_edit_context(repo, diff=_runs(lines), token_budget=budget)
    assert [t.name for t in out.edit_targets] == names[:3]
    assert [d.unit_id for d in out.definitions] == ["f1", "f2", "f3"]
    assert out.names_not_read == names[3:]
    (trace,) = [t for t in repo.traces if t["route"] == "edit_context_diff_batch"]
    assert (trace["args"]["read_n"], trace["args"]["unread_n"]) == (3, 7)


def test_a_definition_two_reads_return_is_priced_once(monkeypatch) -> None:
    """A run in a lambda reads it with the function around it, and a run in that function
    reads the function alone: a budget one token short of two copies of the function
    answers both."""
    from server.code.domain.units import estimate_unit_tokens

    monkeypatch.setattr(settings, "code_edit_context_diff_reads", 8)
    rows = [
        edit_row("run", "pkg.a.x::run", "pkg/a/x.py", start_line=1, end_line=40),
        edit_row("cb", "pkg.a.x::run::$lambda", "pkg/a/x.py", start_line=20, end_line=25),
    ]
    whole = run_edit_context(EditRepo(rows), diff=_runs([22, 30]))
    sizes = {d.unit_id: estimate_unit_tokens(d) for d in whole.definitions}
    assert sorted(sizes) == ["cb", "run"]
    budget = sizes["cb"] + 2 * sizes["run"] - 1
    out = run_edit_context(EditRepo(rows), diff=_runs([22, 30]), token_budget=budget)
    assert [t.name for t in out.edit_targets] == ["pkg/a/x.py:22", "pkg/a/x.py:30"]
    assert [d.unit_id for d in out.definitions] == ["cb", "run"]
    assert not out.names_not_read


def test_a_token_budget_caps_the_names_sent_back() -> None:
    """The names a budget cut, sent back as `names` with the same budget, are cut the
    same way: the ones that fit are answered and the rest listed."""
    from server.code.domain.units import estimate_unit_tokens

    names = [f"pkg/a/x.py:{10 * n + 1}" for n in range(1, 4)]
    whole = run_edit_context(EditRepo(_definitions(3)), names=names)
    budget = sum(estimate_unit_tokens(d) for d in whole.definitions[:2])
    repo = EditRepo(_definitions(3))
    out = run_edit_context(repo, names=names, token_budget=budget)
    assert [t.name for t in out.edit_targets] == names[:2]
    assert [d.unit_id for d in out.definitions] == ["f1", "f2"]
    assert out.names_not_read == names[2:]
    (trace,) = [t for t in repo.traces if t["route"] == "edit_context_named_batch"]
    assert (trace["args"]["read_n"], trace["args"]["unread_n"]) == (2, 1)


def test_a_first_read_past_the_budget_is_answered() -> None:
    """A definition larger than the budget by itself is answered when it comes first, so
    names sent back always get an answer, and the names after it are listed."""
    names = [f"pkg/a/x.py:{10 * n + 1}" for n in range(1, 4)]
    out = run_edit_context(EditRepo(_definitions(3)), names=names, token_budget=1)
    assert [t.name for t in out.edit_targets] == names[:1]
    assert [d.unit_id for d in out.definitions] == ["f1"]
    assert out.names_not_read == names[1:]


def test_a_name_sharing_a_kept_read_is_answered_past_the_cut() -> None:
    """A name after the cut whose read a kept name shares costs nothing and is answered
    with it, not listed to be read again."""
    from server.code.domain.units import estimate_unit_tokens

    names = ["pkg/a/x.py:11", "pkg/a/x.py:21", "pkg/a/x.py:12"]
    whole = run_edit_context(EditRepo(_definitions(2)), names=names)
    sizes = {d.unit_id: estimate_unit_tokens(d) for d in whole.definitions}
    budget = sizes["f1"] + sizes["f2"] // 2
    out = run_edit_context(EditRepo(_definitions(2)), names=names, token_budget=budget)
    assert [t.name for t in out.edit_targets] == ["pkg/a/x.py:11", "pkg/a/x.py:12"]
    assert [d.unit_id for d in out.definitions] == ["f1"]
    assert out.names_not_read == ["pkg/a/x.py:21"]


def test_a_name_sharing_a_kept_read_with_candidates_is_cut() -> None:
    """Each name's target repeats its read's candidates, so a name past the cut that shares
    a kept read but has candidates is listed, not answered over the budget."""
    from server.code.api.models_symbol import CodeSymbolOutput
    from server.code.app.symbol.symbol import _cut_to_budget
    from server.code.domain.units import estimate_json_tokens

    shared = CodeSymbolOutput(definitions=[], candidates=[{"name": "pkg.Foo.bar"}])
    other = CodeSymbolOutput(definitions=[], candidates=[{"name": "pkg.Baz.bar"}])
    names = ["pkg.Foo.bar", "pkg.Baz.bar", "bar"]
    keys = {"pkg.Foo.bar": "foo", "pkg.Baz.bar": "baz", "bar": "foo"}
    by_name = {"pkg.Foo.bar": shared, "pkg.Baz.bar": other, "bar": shared}
    budget = estimate_json_tokens(shared.candidates)
    kept, unread, reads = _cut_to_budget(names, keys, names, [], by_name, budget)
    assert (kept, unread, list(reads)) == (["pkg.Foo.bar"], names[1:], ["pkg.Foo.bar"])


@pytest.mark.parametrize("one", [{"name": "a.py:1"}, {"clues": ["def f"]}])
def test_a_token_budget_needs_a_diff_or_names(one) -> None:
    with pytest.raises(ValidationError, match="token_budget caps the answer of a diff or names"):
        run_edit_context(EditRepo([]), token_budget=100, **one)


@pytest.mark.parametrize("other", [{"names": ["a.py:1"]}, {"name": "f"}, {"clues": ["def f"]}])
def test_a_diff_is_sent_alone(other) -> None:
    with pytest.raises(ValidationError, match="diff cannot be combined"):
        run_edit_context(EditRepo([]), diff=DIFF, **other)


def test_a_diff_that_changes_no_kept_file_is_refused() -> None:
    deleted = "--- a/gone.py\n+++ /dev/null\n@@ -1,1 +0,0 @@\n-x = 1\n"
    makefile = _changed("Makefile")
    renamed = "diff --git a/a.py b/b.py\nsimilarity index 100%\nrename from a.py\nrename to b.py\n"
    for diff in (deleted, makefile, renamed, "not a diff"):
        with pytest.raises(ValidationError, match="changes no line of a file it keeps"):
            run_edit_context(EditRepo([]), diff=diff)
    docs = _changed("docs/a.md")
    with pytest.raises(ValidationError, match="changes only files the index reads no definit"):
        run_edit_context(EditRepo([]), diff=docs)


def test_a_path_longer_than_a_name_is_refused_by_its_name(monkeypatch) -> None:
    monkeypatch.setattr(settings, "code_edit_context_diff_reads", 8)
    path = "a" * 1022 + ".py"
    diff = f"--- a/{path}\n+++ b/{path}\n@@ -1 +1 @@\n-x\n+y\n"
    with pytest.raises(ValidationError, match=f"diff names '{path[:20]}.*1024 characters"):
        run_edit_context(EditRepo([]), diff=diff)
    # past the read bound too: the whole diff is refused, not a later call's names
    head = "".join(f"--- a/s{n}.py\n+++ b/s{n}.py\n@@ -1 +1 @@\n-x\n+y\n" for n in range(8))
    with pytest.raises(ValidationError, match=f"diff names '{path[:20]}.*1024 characters"):
        run_edit_context(EditRepo([]), diff=head + diff)


def test_files_without_definitions_name_no_line(monkeypatch) -> None:
    """Files the index reads no definitions from take none of the reads: by the language it
    recorded for a file it holds, else by the path and the ingest's denylist. A templated
    manifest, a YAML only its text marks as one, reads by its recorded language."""
    monkeypatch.setattr(settings, "code_ingest_denylist_builtin", True)

    template = "deploy/c/templates/pod.yaml"
    lang = detect_lang(template, b"apiVersion: v1\nkind: Pod\nname: {{ .Values.name }}\n")
    assert is_lane(template, lang) and not is_lane(template, detect_lang(template, b""))
    skipped = ["docs/a.md", "docs/b.mdx", "web/a.html", "notes.txt", "deploy/values.yaml"]
    skipped += ["vendor/lib/x.go", "web/app.min.js"]  # files the ingest's denylist refuses
    read = ["pkg/a/x.py", "cmake/x.cmake", "CMakeLists.txt", "web/a.ts", template]
    read += ["web/api.generated.ts"]  # refused only as generated: the ingest declares it
    diff = "".join(_changed(p) for p in skipped + read)
    out = run_edit_context(EditRepo([GET_IN_X], langs={template: lang}), diff=diff)
    assert _read(out) == [f"{p}:3" for p in read]
    # a path a `path:line` name cannot spell names no line at all
    assert changed_line_names(_changed("Makefile")) == []
    # nine docs hunks ahead of the code, past a bound of eight: the read still goes to the
    # code's line
    monkeypatch.setattr(settings, "code_edit_context_diff_reads", 8)
    docs = "--- a/docs/a.md\n+++ b/docs/a.md\n" + "".join(
        f"@@ -{n} +{n} @@\n-a\n+b\n" for n in range(1, 18, 2)
    )
    out = run_edit_context(EditRepo([GET_IN_X]), diff=docs + _changed("pkg/a/x.py"))
    assert [t.name for t in out.edit_targets] == ["pkg/a/x.py:3"]
    assert not out.names_not_read


def test_a_source_file_whose_last_ingest_failed_is_read_by_its_path() -> None:
    # a file over the size cap keeps its older definitions and records no language
    out = run_edit_context(
        EditRepo([GET_IN_X], errored=("web/big.ts", "docs/big.md")),
        diff=_changed("web/big.ts") + _changed("docs/big.md"),
    )
    assert [t.name for t in out.edit_targets] == ["web/big.ts:3"]


def test_a_repository_entrys_prefixes_and_excludes_take_no_reads(monkeypatch) -> None:
    entry = repo_config(path_prefixes=("src/",), exclude=("src/gen/**",))
    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: entry)

    diff = "".join(_changed(p) for p in ["utils/tool.py", "src/gen/api.py", "src/app.py"])
    assert _read(run_edit_context(EditRepo([]), diff=diff)) == ["src/app.py:3"]
    outside = _changed("utils/tool.py")
    with pytest.raises(ValidationError, match="a path the repository entry leaves out"):
        run_edit_context(EditRepo([]), diff=outside)


def test_runs_past_the_listed_bound_are_counted(monkeypatch) -> None:
    """One name per definition past the bound is listed, at most DIFF_NAMES_LISTED, and
    the rest are counted."""
    monkeypatch.setattr(settings, "code_edit_context_diff_reads", 8)
    count = 8 + DIFF_NAMES_LISTED + 5
    out = run_edit_context(
        EditRepo(_definitions(count)), diff=_runs([10 * n + 1 for n in range(1, count + 1)])
    )
    assert len(out.edit_targets) == 8 and len(out.names_not_read) == DIFF_NAMES_LISTED
    assert out.names_not_listed == 5 and out.model_dump()["names_not_listed"] == 5


def test_a_failed_read_cancels_the_queued_ones(monkeypatch) -> None:
    """A diff's batch fails with its first failed read; of the reads queued for the gate,
    at most the one its freed slot wakes starts."""
    from server.code.app.symbol import symbol

    started: list[str] = []
    running: set[str] = set()
    read = symbol._edit_context_for_target

    async def first_fails(input, target, **kwargs):
        started.append(target.name)
        if target.name == "pkg/a/x.py:1":
            await asyncio.sleep(0.01)  # the first round has started
            raise BackendUnavailableError("the index did not answer")
        running.add(target.name)
        try:
            await asyncio.sleep(0.05)
            return await read(input, target, **kwargs)
        finally:
            running.discard(target.name)

    monkeypatch.setattr(symbol, "_edit_context_for_target", first_fails)
    rows = [
        {**edit_row(f"f{n}", f"pkg.a.x::f{n}", "pkg/a/x.py"), "start_line": n, "end_line": n}
        for n in range(1, 41, 2)
    ]
    hunks = "".join(f"@@ -{n},1 +{n},1 @@\n-a\n+b\n" for n in range(1, 41, 2))
    left: list[set[str]] = []
    with pytest.raises(BackendUnavailableError):
        run_edit_context(
            EditRepo(rows),
            after=lambda: left.append(set(running)),
            diff=f"--- a/pkg/a/x.py\n+++ b/pkg/a/x.py\n{hunks}",
        )
    assert len(started) <= 9  # the first round, and one a freed slot may start
    assert left == [set()]  # none still running once the call has failed


def test_a_diffs_read_sources_are_read_per_round_of_eight_targets(monkeypatch) -> None:
    """Each round of eight targets reads its sources with the caps one call of eight has,
    after the round before it; a source two rounds read is listed once, with both rounds'
    sites."""
    from server.code.api.models_symbol import (
        CodeEditContextTarget,
        CodeEditReadSite,
        CodeEditReadSource,
    )
    from server.code.app.symbol import edit_reads

    rounds: list[set[int]] = []
    running = peak = 0

    async def read(org, ns, definitions, resolved):
        nonlocal running, peak
        rounds.append(resolved)
        running += 1
        peak = max(peak, running)
        await asyncio.sleep(0)  # a round still reading when the next could start
        running -= 1
        site = CodeEditReadSite(path="a.py", symbol="f", line=min(resolved))
        body = {"path": "m.py", "start_line": 1, "end_line": 2, "commit": "c", "body": "x"}
        return [CodeEditReadSource(qualified_name="M.get", sites=[site], **body)]

    monkeypatch.setattr(edit_reads, "read_sources_for_definitions", read)
    targets = [
        CodeEditContextTarget(name=f"a.py:{n}", status="resolved", definition_indices=[n])
        for n in range(20)
    ]
    sources = asyncio.run(edit_reads.batch_read_sources("org", "ns", [], targets))
    assert rounds == [set(range(8)), set(range(8, 16)), set(range(16, 20))]
    assert peak == 1  # one round after another
    assert len(sources) == 1 and [s.line for s in sources[0].sites] == [0, 8, 16]


def test_a_round_is_eight_targets_that_bring_new_definitions(monkeypatch) -> None:
    """A target whose definitions earlier targets brought, or that is not resolved, takes
    no place in a round; each round holds eight targets that bring new definitions."""
    from server.code.api.models_symbol import CodeEditContextTarget
    from server.code.app.symbol import edit_reads

    rounds: list[set[int]] = []

    async def read(org, ns, definitions, resolved):
        rounds.append(resolved)
        return []

    monkeypatch.setattr(edit_reads, "read_sources_for_definitions", read)
    defs = [0] * 8 + list(range(1, 9)) + [0, 1]  # the last two were read in earlier rounds
    targets = [
        CodeEditContextTarget(name=f"a.py:{n}", status="resolved", definition_indices=[d])
        for n, d in enumerate(defs)
    ]
    targets.insert(3, CodeEditContextTarget(name="a.py:99", status="not_found"))
    asyncio.run(edit_reads.batch_read_sources("org", "ns", [], targets))
    assert rounds == [set(range(8)), {8}]


def test_targets_of_one_definition_read_its_sources_once(monkeypatch) -> None:
    """Twenty runs in one function resolve to one definition: one round reads its
    sources, not one per eight targets."""
    from server.code.api.models_symbol import CodeEditContextTarget
    from server.code.app.symbol import edit_reads

    rounds: list[set[int]] = []

    async def read(org, ns, definitions, resolved):
        rounds.append(resolved)
        return []

    monkeypatch.setattr(edit_reads, "read_sources_for_definitions", read)
    targets = [
        CodeEditContextTarget(name=f"a.py:{n}", status="resolved", definition_indices=[0])
        for n in range(20)
    ]
    asyncio.run(edit_reads.batch_read_sources("org", "ns", [], targets))
    assert rounds == [{0}]


def test_a_failed_file_read_cancels_the_queued_files() -> None:
    """A diff over 20 files whose first file's read fails fails the call with that error,
    and at most one file past the first eight starts."""

    running: set[str] = set()

    class FirstFails(EditRepo):
        started: list[str] = []

        async def functions_for_paths(self, org, ns, paths, **kw):
            FirstFails.started += paths
            if paths == ["pkg/m0.py"]:
                await asyncio.sleep(0.01)
                raise BackendUnavailableError("the index did not answer")
            running.update(paths)
            try:
                await asyncio.sleep(1)
                return await super().functions_for_paths(org, ns, paths, **kw)
            finally:
                running.difference_update(paths)

    rows = [
        {**edit_row("f", f"pkg.m{n}::f", f"pkg/m{n}.py"), "start_line": 1, "end_line": 3}
        for n in range(20)
    ]
    diff = "".join(
        f"--- a/pkg/m{n}.py\n+++ b/pkg/m{n}.py\n@@ -2,1 +2,1 @@\n-a\n+b\n" for n in range(20)
    )
    left: list[set[str]] = []
    with pytest.raises(BackendUnavailableError):
        run_edit_context(FirstFails(rows), after=lambda: left.append(set(running)), diff=diff)
    assert len(FirstFails.started) <= 9  # the first round, and one a freed slot may start
    assert left == [set()]  # none still running once the call has failed
