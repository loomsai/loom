"""code.trace frame parsing + code.impact's diff shape.

Parsers only need unit coverage here (the CH legs are exercised through the
handler integration path); the properties pinned are the ones agents rely
on: frame ORDER is preserved, stdlib noise is dropped, hunk ranges narrow
whole files to the functions actually edited, and a co-change partner needs
2+ shared PRs before it may be called "missing"."""

from __future__ import annotations

from server.code.app.symbol.diff import (
    Block,
    Hunk,
    Insertion,
    _parse_unified_diff_full,
    _touched_rows_for_diff,
)
from server.code.app.symbol.trace import _parse_trace_frames

_GDB_TRACE = """
#0  0x00007f in __GI_raise (sig=6) at raise.c:50
#1  0x000055 in DB::MemoryTracker::allocImpl(long, bool) ()
#2  0x000055 in DB::ProcessList::insert(...) at src/Interpreters/ProcessList.cpp:221
#3  0x000055 in std::__1::vector<int>::push_back(int const&) ()
"""

_FATAL_LOG = """
2026.09.07 12:00:00.000 [ 42 ] {} <Fatal> BaseDaemon: ########################################
3. DB::Exception::Exception(...) @ 0x000000001 in /usr/bin/clickhouse
4. DB::InterpreterSelectQuery::execute() @ 0x000000002 in /usr/bin/clickhouse
"""


def test_gdb_frames_ordered_and_filtered() -> None:
    frames = _parse_trace_frames(_GDB_TRACE, 10)
    names = [f["frame"] for f in frames]
    # stdlib/raise noise dropped; symbol order preserved; file:line kept
    assert names[0] == "DB::MemoryTracker::allocImpl"
    assert names[1] == "DB::ProcessList::insert"
    assert "src/Interpreters/ProcessList.cpp:221" in names
    assert not any(n.startswith("std::") for n in names)


def test_fatal_log_frames() -> None:
    names = [f["frame"] for f in _parse_trace_frames(_FATAL_LOG, 10)]
    assert names == ["DB::Exception::Exception", "DB::InterpreterSelectQuery::execute"]


def test_frames_dedupe_and_cap() -> None:
    trace = "\n".join(["at DB::A::f() from DB::B::g()"] * 30)
    frames = _parse_trace_frames(trace, 3)
    assert [f["frame"] for f in frames] == ["DB::A::f", "DB::B::g"]


def test_diff_parse_new_side_ranges() -> None:
    diff = """\
--- a/src/A.cpp
+++ b/src/A.cpp
@@ -10,4 +12,6 @@ void f()
 ctx
+added
@@ -50 +58 @@
-x
+y
--- a/src/Gone.cpp
+++ /dev/null
@@ -1,3 +0,0 @@
"""
    ranges, _, _ = _parse_unified_diff_full(diff)
    assert ranges["src/A.cpp"] == [(12, 17), (58, 58)]
    assert "Gone.cpp" not in str(set(ranges) - {"src/A.cpp"})


def test_a_hunk_shorter_than_its_counts_does_not_swallow_the_next_file() -> None:
    """A hunk with fewer lines than its header counts ends at the next file's header."""
    one = "--- a/{p}\n+++ b/{p}\n@@ -{n},2 +{n},3 @@ f()\n+x\n"
    diff = one.format(p="src/A.cpp", n=12) + one.format(p="tests/t.sql", n=1) + "+++ b/src/B.cpp\n"
    ranges, _, changes = _parse_unified_diff_full(diff)
    assert list(ranges) == ["src/A.cpp", "tests/t.sql", "src/B.cpp"]
    assert changes["src/A.cpp"] == [
        Hunk("f", (), (Insertion(11),), (Block(11, 12, (), ("x",)),), (12, 3))
    ]
    assert changes["src/B.cpp"] == []


def test_diff_parse_tolerates_garbage() -> None:
    assert _parse_unified_diff_full("not a diff\n@@ nonsense @@\n")[0] == {}


_CONTEXT_DIFF = """\
diff --git a/pkg/m.py b/pkg/m.py
--- a/pkg/m.py
+++ b/pkg/m.py
@@ -8,9 +8,10 @@ def before(x):
     return x
 
 
 def edited(y):
-    a = 1
-    b = 2
+    a = 2
     return a
+
+NEW = 1
 
 
@@ -40,3 +41,3 @@ def other(z):
 def decorated():
--- a removed line that reads like a file header
+++ and its replacement
     pass
"""


def test_diff_parse_old_side_changes_skip_context_lines() -> None:
    """The index holds the revision a diff starts from, so the changed lines are counted
    on the old side: a replaced run is its removed lines, an added run with nothing
    removed is an insertion after the old line above it, context lines are neither."""
    _, names, changes = _parse_unified_diff_full(_CONTEXT_DIFF)
    first, second = changes["pkg/m.py"]
    assert names["pkg/m.py"] == {"before", "other"}
    assert first._replace(old_lines=()) == Hunk(
        "before",
        ((12, 13),),
        (Insertion(14),),
        # each run of changed lines with its text: old lines from `after + 1`, new from
        # `new`, and the context line above it
        (
            Block(11, 12, ("    a = 1", "    b = 2"), ("    a = 2",), "def edited(y):"),
            Block(14, 14, (), ("", "NEW = 1"), "    return a"),
        ),
        (8, 10),
    )
    header, replacement = (
        "-- a removed line that reads like a file header",
        "++ and its replacement",
    )
    assert second._replace(old_lines=()) == Hunk(
        "other",
        ((41, 41),),
        (),
        (Block(40, 42, (header,), (replacement,), "def decorated():"),),
        (41, 3),
    )


def test_a_hunk_sent_without_its_lines_changes_what_its_header_says() -> None:
    """The hooks send headers only, from a zero-context diff: `-12,3 +12` replaces lines 12
    to 14 with line 12 and `-20,0` inserts after line 20, which is what the same hunks say
    with lines."""
    headers = (
        "+++ b/a.py\n@@ -12,3 +12 @@ f(\n@@ -20,0 +19,2 @@\n--- a/b.py\n+++ b/b.py\n@@ -7 +7 @@\n"
    )
    whole = (
        "+++ b/a.py\n@@ -12,3 +12 @@ f(\n-a\n-b\n-c\n+d\n@@ -20,0 +19,2 @@\n+e\n+f\n"
        "--- a/b.py\n+++ b/b.py\n@@ -7 +7 @@\n-g\n+h\n"
    )
    _, _, sent = _parse_unified_diff_full(headers)
    assert sent == {
        "a.py": [
            Hunk("f", ((12, 14),), (), (), (12, 1)),
            Hunk("", (), (Insertion(20),), (), (19, 2)),
        ],
        "b.py": [Hunk("", ((7, 7),), (), (), (7, 1))],
    }
    # the same changes; only the hunks sent with their lines carry their text
    got = _parse_unified_diff_full(whole)[2]
    assert {
        p: [h._replace(blocks=(), old_lines=()) for h in hunks] for p, hunks in got.items()
    } == sent


def test_added_text_says_whether_it_decorates_or_continues_the_line_above() -> None:
    """With its lines, a hunk says what an insertion is: decorators only, or text indented
    as deep as the old line above it. A hunk sent without its lines says neither."""
    diff = """\
+++ b/pkg/m.py
@@ -9,2 +9,3 @@
 
+@cached
 def f():
@@ -20,2 +21,4 @@ def f():
     return 1
+    # appended to f
+    x = 2
 
@@ -29,2 +32,5 @@
 
+@cached
+def new():
+    pass
 def g():
"""
    _, _, changes = _parse_unified_diff_full(diff)
    assert [h.inserted for h in changes["pkg/m.py"]] == [
        (Insertion(9, decorates=True),),
        (Insertion(20, continues=True),),
        # a decorated function added above g is not a decorator of g
        (Insertion(29),),
    ]


def _row(sid: str, name: str, start: int, end: int, kind: str = "function") -> dict:
    return {
        "symbol_id": sid,
        "qualified_name": name,
        "path": "pkg/m.py",
        "start_line": start,
        "end_line": end,
        "tier": "treesitter",
        "kind": kind,
    }


_ROWS = [
    _row("c", "m::C", 10, 60, "class"),
    _row("a", "m::C::as_sql", 12, 20),
    _row("b", "m::C::other", 22, 30),
    _row("n", "m::C::other::inner", 24, 26),
    _row("d", "m::D", 70, 90, "class"),
    _row("e", "m::D::as_sql", 72, 80),
]


def _touched(*hunks: Hunk) -> tuple[list[str], int]:
    rows, _, unmapped = _touched_rows_for_diff(_ROWS, {"pkg/m.py": list(hunks)})
    return [r["qualified_name"] for r in rows], unmapped


def test_a_changed_line_touches_the_innermost_definition_only() -> None:
    # a header naming `as_sql` selects neither same-named method: the line decides
    assert _touched(Hunk("as_sql", ((25, 25),), ())) == (["m::C::other::inner"], 0)
    assert _touched(Hunk("as_sql", ((23, 23),), ())) == (["m::C::other"], 0)
    # a class attribute between two methods is the class's own line
    assert _touched(Hunk("as_sql", ((21, 21),), ())) == (["m::C"], 0)
    # a removed range is each of its lines: the method's tail, the class line, the next method
    assert _touched(Hunk("", ((19, 22),), ())) == (["m::C", "m::C::as_sql", "m::C::other"], 0)


def test_an_insertion_sits_in_the_definition_that_holds_both_lines_around_it() -> None:
    assert _touched(Hunk("", (), (Insertion(15),))) == (["m::C::as_sql"], 0)
    # after a method's last line: between that method and the next, so the class
    assert _touched(Hunk("", (), (Insertion(20),))) == (["m::C"], 0)
    # above a method, the line is the class's: a method added there is not the one below
    assert _touched(Hunk("", (), (Insertion(11),))) == (["m::C"], 0)
    # directly above a top-level definition and inside no other: a new definition the
    # index does not hold, so the one below is not touched
    assert _touched(Hunk("", (), (Insertion(69),))) == ([], 1)


def test_added_text_places_an_insertion_the_line_numbers_cannot() -> None:
    # decorators edit the definition that starts on the next line
    assert _touched(Hunk("", (), (Insertion(69, decorates=True),))) == (["m::D"], 0)
    assert _touched(Hunk("", (), (Insertion(11, decorates=True),))) == (["m::C::as_sql"], 0)
    # Python text as deep as the line above continues the definition that line ends: the
    # method, and for two definitions ending on one line the inner one
    assert _touched(Hunk("", (), (Insertion(20, continues=True),))) == (["m::C::as_sql"], 0)
    assert _touched(Hunk("", (), (Insertion(26, continues=True),))) == (["m::C::other::inner"], 0)
    # where indentation is not the block structure it says nothing
    rows = [{**r, "path": "src/m.cpp"} for r in _ROWS]
    touched, _, _ = _touched_rows_for_diff(
        rows, {"src/m.cpp": [Hunk("", (), (Insertion(20, continues=True),))]}
    )
    assert [r["qualified_name"] for r in touched] == ["m::C"]


def test_a_shallower_run_after_a_definitions_last_line_is_not_placed() -> None:
    """A class and its last method end on one line. Text added below it and indented less
    than it may be the method's (after a nested block) or the class's (a new method): the
    rows carry no column to tell, so the run touches neither and is counted."""
    rows = [_row("c", "m::C", 10, 20, "class"), _row("a", "m::C::last", 12, 20, "method")]

    def touched(body: str) -> tuple[list[str], int]:
        added = body.count("\n+")
        diff = f"+++ b/pkg/m.py\n@@ -20,2 +20,{2 + added} @@ class C:\n{body}"
        found, _, unmapped = _touched_rows_for_diff(rows, _parse_unified_diff_full(diff)[2])
        return [r["qualified_name"] for r in found], unmapped

    assert touched("         return 1\n+\n+    def added(self):\n+        return 2\n \n") == ([], 1)
    assert touched("             do(x)\n+        return 1\n \n") == ([], 1)
    # as deep as the line above: the method's
    assert touched("         return 1\n+        x = 2\n \n") == (["m::C::last"], 0)


def test_lines_in_no_definition_are_counted_and_a_header_does_not_claim_them() -> None:
    # module level, after C: the header names the function above, whose body ended
    assert _touched(Hunk("as_sql", ((64, 65),), (Insertion(66),))) == ([], 3)
    # a header may claim any range: only the lines inside the file's definitions are walked
    names, unmapped = _touched(Hunk("", ((1, 10**9),), ()))
    assert names == [r["qualified_name"] for r in _ROWS] and unmapped == 10**9 - 72


def test_a_header_names_only_the_nearest_definition_above_and_only_one_without_a_body() -> None:
    rows = [_row("d", "m::f", 5, 5), _row("b", "m::f", 30, 40)]

    def via(first: int) -> list[tuple[str, str]]:
        touched, _, _ = _touched_rows_for_diff(
            rows, {"pkg/m.py": [Hunk("f", ((first, first),), ())]}
        )
        return [(r["symbol_id"], r["via"]) for r in touched]

    # below a one-line row the index holds no body of: the header is all there is
    assert via(10) == [("d", "header")]
    # below the definition with a body, the name is that one's, and its body ended
    assert via(50) == []


def test_overlapping_hunks_cost_one_walk_of_the_file() -> None:
    """A headers-only diff may hold thousands of hunks that each claim most of a large
    file. Their ranges are merged before the walk: the touched set is what one hunk over
    the same lines gives, and each line is counted once."""
    rows = [_row(f"f{i}", f"m::f{i}", 1 + 50 * i, 40 + 50 * i) for i in range(2_000)]
    hunks = [Hunk("", ((1 + i, 100_000),), ()) for i in range(10_000)]
    touched, _, unmapped = _touched_rows_for_diff(rows, {"pkg/m.py": hunks})
    assert len(touched) == 2_000 and unmapped == 100_000 - 2_000 * 40
    # a hunk whose lines sit in no definition does not hide behind the others
    gap = Hunk("", ((41, 50),), (Insertion(45),))
    assert _touched_rows_for_diff(rows, {"pkg/m.py": [gap] * 3})[2] == 11


# ---- Python frames --------------------------------------------------------------------

_PY_TRACE = """\
It fails on save:

Traceback (most recent call last):
  File "/home/me/app.py", line 3, in <module>
    run()
  File "/venv/lib/python3.11/site-packages/pkg/models/query.py", line 88, in combine
    return self._merge(other)
           ^^^^^^^^^^^^^^^^^^
  File "/venv/lib/python3.11/site-packages/pkg/models/query.py", line 120, in _merge
    raise ValueError("cannot merge")
ValueError: cannot merge

During handling of the above exception, another exception occurred:

Traceback (most recent call last):
  File "/venv/lib/python3.11/site-packages/pkg/api.py", line 12, in send
    return call()
RuntimeError: gave up

What should `Query.combine` do here?
"""

_NOTEBOOK_TRACE = """\
AttributeError                            Traceback (most recent call last)
File ~/env/lib/site-packages/pkg/figure.py:340, in Figure.draw(self, renderer)
    338 for ax in self.axes:
    339     pass
--> 340 ax.apply_aspect(locator(ax, None))

C:\\Users\\me\\env\\lib\\site-packages\\pkg\\locator.py in __call__(self, ax, renderer)
     71 def __call__(self, ax, renderer):
---> 73     bbox = self.get_window_extent(renderer)

AttributeError: 'NoneType' object has no attribute '_get_renderer'
"""


def _python(trace: str) -> list[dict]:
    return [f for f in _parse_trace_frames(trace, 40) if f["kind"] == "function"]


def test_python_frames_carry_file_function_line_and_printed_source() -> None:
    frames = _python(_PY_TRACE)
    # in the order printed, with the traceback each is in
    assert [(f["function"], f["line"], f["code"], f["trace"]) for f in frames] == [
        ("<module>", 3, "run()", 1),
        ("combine", 88, "return self._merge(other)", 1),
        ("_merge", 120, 'raise ValueError("cannot merge")', 1),
        ("send", 12, "return call()", 2),
    ]
    assert frames[1]["path"] == "/venv/lib/python3.11/site-packages/pkg/models/query.py"
    # the notebook forms: the class a frame prints, and the line its arrow marks
    assert [(f["function"], f["line"], f["code"]) for f in _python(_NOTEBOOK_TRACE)] == [
        ("Figure.draw", 340, "ax.apply_aspect(locator(ax, None))"),
        ("__call__", 73, "bbox = self.get_window_extent(renderer)"),
    ]
    # a test runner's short form
    assert [
        f["frame"] for f in _python("pkg/tests/test_q.py:41: in test_merge\n    q.merge()")
    ] == ["pkg/tests/test_q.py:41 in test_merge"]
    # frames printed without their source: the next frame is not the source of the first
    bare = '  File "/v/pkg/a.py", line 2, in f\n  File "/v/pkg/b.py", line 3, in g\n    g()\n'
    assert [(f["function"], f["code"]) for f in _python(bare)] == [("f", ""), ("g", "g()")]
    # a line number too long to be one is no frame
    assert _python(f'File "/v/pkg/a.py", line {"9" * 5000}, in f') == []
    # prose that mentions a file is no frame
    assert _python("see pkg/models/query.py in the combine() docs, and File menus") == []


def test_the_text_outside_python_tracebacks_keeps_the_prose_only() -> None:
    from server.code.app.symbol.trace import python_frames, text_outside_python_traces

    def outside(text: str) -> list[str]:
        return text_outside_python_traces(text, python_frames(text.splitlines())).splitlines()

    assert outside(_PY_TRACE) == [
        "It fails on save:",
        "",
        "",
        "During handling of the above exception, another exception occurred:",
        "",
        "",
        "What should `Query.combine` do here?",
    ]
    # a frame printed twice (recursion) leaves no line behind, and the closing line is
    # the exception's class whatever its name ends with
    frame = '  File "/v/pkg/a.py", line 2, in walk\n    return walk(node.next)\n'
    assert outside(f"{frame}{frame}pkg.errors.ImproperlyConfigured: no settings\nwhy?") == ["why?"]
    assert outside(f"{frame}KeyboardInterrupt\nwhy?") == ["why?"]
    # the message goes with its class, and so does prose of that shape under a traceback
    # pasted without its exception line; prose of any other shape stays
    assert outside(f"{frame}AttributeError: no attribute '_get_renderer'\nwhy?") == ["why?"]
    assert outside(f"{frame}Note: Query.combine keeps it\nwhy?") == ["why?"]
    assert outside(f"{frame}The alias: Query.combine keeps it") == [
        "The alias: Query.combine keeps it"
    ]
    # a test runner's frame, its source and the `E` line that closes it
    runner = "pkg/tests/test_q.py:41: in test_merge\n    q.merge()\nE   pkg.errors.MergeError: no\n"
    assert outside(runner + "why?") == ["why?"]
    # an expression over several lines: every line printed deeper than its frame
    several = (
        '  File "/v/pkg/a.py", line 2, in walk\n'
        "    return self.combine(\n"
        "           ~~~~~~~~~~~~^\n"
        "        other.alias,\n"
        "        ^^^^^^^^^^^^\n"
        "    )\n"
        "ValueError: no\nwhy?"
    )
    assert outside(several) == ["why?"]
    assert python_frames(several.splitlines())[0]["code"] == "return self.combine("
    plain = "DB::A::f() failed at src/A.cpp:12"
    assert text_outside_python_traces(plain, python_frames(plain.splitlines())) is plain


def test_a_numbered_line_is_a_notebooks_source_only_printed_deeper_than_its_frame() -> None:
    from server.code.app.symbol.trace import python_frames, text_outside_python_traces

    # a notebook pads its numbered lines under the frame: the frame takes them, and its
    # source is the line of the arrow
    first = _python(_NOTEBOOK_TRACE)[0]
    assert (first["code"], first["lines"]) == ("ax.apply_aspect(locator(ax, None))", (1, 4))
    # a line that starts with a number at the frame's own depth is the reporter's text:
    # it ends the frame and stays in the text the name lookup reads
    frame = 'File "/v/pkg/query.py", line 65, in combine\n    return rhs\n'
    report = frame + "3 calls of bulk_update() fail\n"
    frames = python_frames(report.splitlines())
    assert [(f["code"], f["lines"]) for f in frames] == [("return rhs", (0, 1))]
    assert text_outside_python_traces(report, frames) == "3 calls of bulk_update() fail"
    # printed deeper than the frame it is a numbered source line, not the frame's source
    padded = python_frames((frame + "    66 return lhs\n").splitlines())
    assert [(f["code"], f["lines"]) for f in padded] == [("return rhs", (0, 2))]


def test_a_python_traceback_over_the_cap_keeps_its_innermost_frames() -> None:
    trace = "".join(f'  File "/v/pkg/m.py", line {i}, in f{i}\n    go()\n' for i in range(20))
    assert [f["function"] for f in _parse_trace_frames(trace, 3)] == ["f17", "f18", "f19"]
    # a native backtrace keeps its first frames, with or without Python frames before it
    native = "".join(f"#{i} 0x0 in DB::C{i}::run()\n" for i in range(20))
    first = [f"DB::C{i}::run" for i in range(3)]
    assert [f["frame"] for f in _parse_trace_frames(native, 3)] == first
    assert [f["frame"] for f in _parse_trace_frames(trace + native, 3)] == first
    # and the places it leaves go to the innermost Python frames
    mixed = _parse_trace_frames(trace + native[:27], 3)
    assert [f.get("function") or f["frame"] for f in mixed] == ["f18", "f19", "DB::C0::run"]


def test_code_trace_resolves_a_python_frame_by_path_tail_and_name() -> None:
    import asyncio

    from server.code.app.symbol.trace import _resolve_frames, python_frame_paths

    def sym(name: str, start: int, end: int) -> dict:
        return {
            "name": name,
            "qualified_name": f"pkg.query::Query::{name}",
            "path": "src/pkg/query.py",
            "start_line": start,
            "end_line": end,
            "symbol_id": f"{name}:{start}",
        }

    class _Repo:
        def __init__(self, tier: str) -> None:
            self.tier = tier
            self.read: list[tuple[str, list[str]]] = []

        async def live_symbols_for_paths(self, org, ns, paths, tier):
            self.read.append((tier, paths))
            nested = {**sym("wrapper", 5, 9), "qualified_name": "pkg.query::cached::wrapper"}
            rows = [sym("combine", 60, 70), sym("alias", 80, 82), sym("alias", 83, 90), nested]
            return {"src/pkg/query.py": rows} if tier == self.tier else {}

    def frame(function: str, line: int, path: str = "/venv/site-packages/pkg/query.py") -> dict:
        return {
            "frame": f"{function}:{line}",
            "kind": "function",
            "path": path,
            "function": function,
            "line": line,
        }

    frames = [
        frame("Query.combine", 500),
        frame("alias", 85),
        frame("alias", 500),
        frame("gone", 65),
        frame("RawQuery.combine", 65),  # the class the frame prints is not the file's
        frame("cached.<locals>.wrapper", 7),  # a nested function, as a notebook prints it
    ]
    repo = _Repo("treesitter")
    out, _units = asyncio.run(_resolve_frames(repo, "o", "n", frames))  # type: ignore[arg-type]
    # the only definition of a name is the frame's whatever line the reporter's version
    # printed; among several the line chooses, and a line in none names nothing
    assert [(e["resolved"], e.get("symbol_id")) for e in out] == [
        (True, "combine:60"),
        (True, "alias:83"),
        (False, None),
        (False, None),
        (False, None),
        (True, "wrapper:5"),
    ]
    # one call a tier for the paths of every frame
    tails = sorted(python_frame_paths("/venv/site-packages/pkg/query.py"))
    assert repo.read == [("scip", tails), ("treesitter", tails)]
    # the parser tier is read for the frames the compiler tier left, and not at all
    # when it left none
    other = "/venv/site-packages/pkg/api.py"
    repo = _Repo("scip")
    asyncio.run(_resolve_frames(repo, "o", "n", [frames[0], frame("send", 3, other)]))  # type: ignore[arg-type]
    assert repo.read == [
        ("scip", sorted(tails + python_frame_paths(other))),
        ("treesitter", sorted(python_frame_paths(other))),
    ]
    repo = _Repo("scip")
    asyncio.run(_resolve_frames(repo, "o", "n", frames[:2]))  # type: ignore[arg-type]
    assert [tier for tier, _ in repo.read] == ["scip"]


def test_a_deep_frame_path_costs_code_trace_the_reads_of_its_last_parts() -> None:
    import asyncio

    from server.code.app.symbol.trace import _MAX_PATH_PARTS, _resolve_frames
    from server.code.store.index import CodeRepo

    class _Statements:
        def __init__(self) -> None:
            self.paths: list[int] = []

        async def query_all(self, sql, params):
            self.paths.append(len(params["paths"]))
            return []

    def statements(files: int) -> list[int]:
        frames = _python(
            "".join(
                f'  File "/{"d/" * 5000}pkg/m{n % files}.py", line {n + 1}, in f{n}\n'
                for n in range(40)
            )
        )
        assert len(frames) == 40
        ch = _Statements()
        asyncio.run(_resolve_frames(CodeRepo(ch), "o", "n", frames))  # type: ignore[arg-type]
        return ch.paths

    # a file is as many candidate paths however deep its frame prints it: 40 frames in
    # one file cost one statement a tier, and in 40 files those of 40 files
    a_file = 3 * (_MAX_PATH_PARTS - 1)
    assert statements(1) == [a_file, a_file]
    assert statements(40) == ([100] * 13 + [20]) * 2
