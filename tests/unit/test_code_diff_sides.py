"""A diff's changed lines are placed on the side each one is on: a line it removes on the
old side's definitions, a line it adds on the functions of its new side, parsed as the
ingest parses them. The diffs are git's own, from a repository the test commits to."""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest

from server.code.app.index import pr_overlay as po
from server.code.app.index.ingest_parse import parse_for_ingest
from server.code.app.index.review_brief import reversed_diff
from server.code.app.symbol import impact
from server.code.app.symbol.diff import (
    _parse_unified_diff_full,
    _touched_rows_for_diff,
    inert_lines,
    place_lines,
)
from server.code.store.index.symbol_rank import _prefer_scip

ORG, NS = "o", "n"

PY_SHORT = 'import os\n\n\ndef main():\n    print("a")\n'
# `main` gains a statement and the module a constant below it
PY_LONG = 'import os\n\n\ndef main():\n    print("a")\n    print("b")\n\n\nRETRIES = 3\n'
CPP_SHORT = "int f()\n{\n    int a = 1;\n    return a + 1;\n}\n"
# `f` returns another value, and a global and a function follow it
CPP_LONG = (
    "int f()\n{\n    int a = 1;\n    return a;\n}\n\nint counter = 0;\n\n"
    "int g()\n{\n    return 2;\n}\n"
)
K_BASE = "int k()\n{\n    return 1;\n}\n"
# a registration above the signature it changes, which names `k`
K_HEAD = "static const bool warm = k();\nint k(int step)\n{\n    return 1;\n}\n"


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
        env={
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
            "HOME": str(cwd),
            "PATH": "/usr/bin:/bin",
        },
    ).stdout


def _commits(tmp: Path, path: str, before: str, after: str) -> tuple[str, str, str, str]:
    """(git dir, the first commit, the second, git's diff between them) of a repository
    whose two commits hold `before` and then `after` at `path`."""
    _git(tmp, "init", "-q", "-b", "master")
    (tmp / path).parent.mkdir(parents=True, exist_ok=True)
    (tmp / path).write_text(before)
    _git(tmp, "add", path)
    _git(tmp, "commit", "-q", "-m", "before")
    first = _git(tmp, "rev-parse", "HEAD").strip()
    (tmp / path).write_text(after)
    _git(tmp, "commit", "-qam", "after")
    second = _git(tmp, "rev-parse", "HEAD").strip()
    return str(tmp / ".git"), first, second, _git(tmp, "diff", "--no-renames", first, second)


def _rows(path: str, source: str) -> list[dict[str, Any]]:
    """The parser-tier rows the index holds of `source` at `path`."""
    pf, error = parse_for_ingest(path, source.encode())
    assert pf is not None and not error
    return [
        {
            "symbol_id": f"s-{s.qualified_name}@{s.start_line}",
            "path": path,
            "qualified_name": s.qualified_name,
            "name": s.name,
            "signature": s.signature,
            "start_line": s.start_line,
            "end_line": s.end_line,
            "kind": s.kind,
            "tier": "treesitter",
        }
        for s in pf.symbols
        if s.kind in ("function", "method", "class")
    ]


class _Repo:
    """The index's rows, `index`: `functions_for_paths` reads its parser tier alone."""

    def __init__(self, index: list[dict[str, Any]]) -> None:
        self.index = index

    async def functions_for_paths(
        self, org: str, ns: str, paths: list[str], *, kinds: Any, source_only: bool, **_: Any
    ) -> list[dict[str, Any]]:
        assert source_only
        return [
            dict(r)
            for r in self.index
            if r["path"] in paths and r["kind"] in kinds and r["tier"] == "treesitter"
        ]


async def _placed(
    path: str, index: list[dict[str, Any]], diff: str, overlay: Any, sha: str, key: str
) -> tuple[Any, list[str]]:
    """(the lines `diff` places in no function, the touched rows' `key`), its new side
    read from `overlay` or at `sha`, on the definitions the index serves of `index`."""
    definitions = _prefer_scip([dict(r) for r in index])
    _, _, changes = _parse_unified_diff_full(diff)
    new_side, unread, failed = await impact._new_side(
        _Repo(index), ORG, NS, changes, definitions, overlay, sha
    )
    assert (unread, failed) == ([], False)
    touched, _, _ = _touched_rows_for_diff(definitions, changes, new_side=new_side)
    missed = place_lines(definitions, changes, new_side=new_side).unmapped
    return missed.get(path, []), [t[key] for t in touched]


async def _open(
    path: str,
    base: str,
    head: str,
    diff: str,
    index: list[dict[str, Any]] | None = None,
    *,
    key: str = "qualified_name",
) -> tuple[Any, list[str]]:
    """An open PR: its diff mapped on the index rows of its base (`index`, the parser's
    rows of `base` by default), the lines it adds on the functions its overlay parsed at
    its head, those it adds among them."""
    index = index or _rows(path, base)
    pf, _ = parse_for_ingest(path, head.encode())
    indexed = {r["qualified_name"] for r in index}
    overlay = po.PrOverlay(
        pr_number=7,
        head_sha="h" * 40,
        symbols=po.classify_symbols(list(pf.symbols), indexed, []),
        parsed=[path],
    )
    return await _placed(path, index, diff, overlay, "", key)


def _mirror(monkeypatch: pytest.MonkeyPatch, git_dir: str) -> None:
    """The namespace's mirror is `git_dir`."""
    from server.code.app.index import mirrors
    from server.code.domain.index import repos

    async def history_dir(cfg: Any) -> tuple[str, str]:
        return git_dir, ""

    monkeypatch.setattr(repos, "repo_for_namespace", lambda org, ns: object())
    monkeypatch.setattr(mirrors, "history_dir", history_dir)


async def _merged(
    monkeypatch: pytest.MonkeyPatch,
    git_dir: str,
    parent: str,
    path: str,
    merge: str,
    diff: str,
    index: list[dict[str, Any]] | None = None,
) -> tuple[Any, list[str]]:
    """A merged PR: its diff reversed, mapped on the index rows of the merge commit
    (`index`, the parser's rows of `merge` by default), the lines it adds on the functions
    `code.impact` parses at its parent in the mirror."""
    _mirror(monkeypatch, git_dir)
    index = index or _rows(path, merge)
    return await _placed(path, index, reversed_diff(diff), None, parent, "qualified_name")


async def test_an_open_prs_module_line_below_its_tail_append_is_in_no_function(
    tmp_path: Path,
) -> None:
    """The PR appends a statement to `main` and a constant below it: git writes both as
    one run after `main`'s last line. At the head `main` ends at the statement, so the
    constant is in no function."""
    _, _, _, diff = _commits(tmp_path, "src/m.py", PY_SHORT, PY_LONG)
    assert "@@ -3,3 +3,7 @@" in diff
    assert await _open("src/m.py", PY_SHORT, PY_LONG, diff) == (
        [(9, 9, "added")],
        ["src.m::main"],
    )


async def test_a_merged_prs_deleted_module_line_is_in_no_function(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The merged PR deletes that statement and constant. Read from the merge commit the
    diff adds them back, and at the parent `main` holds the statement alone."""
    git_dir, parent, merge, diff = _commits(tmp_path, "src/m.py", PY_LONG, PY_SHORT)
    assert await _merged(monkeypatch, git_dir, parent, "src/m.py", PY_SHORT, diff) == (
        [(9, 9, "added")],
        ["src.m::main"],
    )


async def test_a_merged_prs_deleted_function_explains_none_of_its_lines(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The merged PR changes `f`'s last statement and deletes the global and the function
    below it. Git aligns `g`'s closing brace with `f`'s, so read from the merge commit one
    block replaces `f`'s statement with `f`'s tail, the global and `g`. At the parent `f`
    holds its tail; `g` is a function the merge commit does not hold, which explains
    nothing, so the global and `g`'s lines are in no function."""
    git_dir, parent, merge, diff = _commits(tmp_path, "src/f.cpp", CPP_LONG, CPP_SHORT)
    assert "-    return 2;\n+    return a + 1;\n }" in diff
    missed, touched = await _merged(monkeypatch, git_dir, parent, "src/f.cpp", CPP_SHORT, diff)
    assert (missed, touched) == (
        [(7, 7, "added"), (9, 9, "added"), (10, 10, "added"), (11, 11, "added")],
        ["f"],
    )


async def test_an_open_prs_added_function_holds_its_lines(tmp_path: Path) -> None:
    """The open PR does the reverse: it changes `f`'s statement and adds the global and
    `g`. At its head `g` is a function, which holds its lines; the global is in none."""
    _, _, _, diff = _commits(tmp_path, "src/f.cpp", CPP_SHORT, CPP_LONG)
    assert "-    return a + 1;\n+    return a;\n+}" in diff
    assert await _open("src/f.cpp", CPP_SHORT, CPP_LONG, diff) == ([(7, 7, "added")], ["f"])


async def test_a_line_above_a_changed_signature_that_names_its_function_is_in_none(
    tmp_path: Path,
) -> None:
    """The block that replaces `k`'s signature adds a registration that calls `k` above
    it. At the head `k` starts at the signature, so the registration is in no function."""
    _, _, _, diff = _commits(tmp_path, "src/k.cpp", K_BASE, K_HEAD)
    assert "-int k()\n+static const bool warm = k();\n+int k(int step)" in diff
    assert await _open("src/k.cpp", K_BASE, K_HEAD, diff) == ([(1, 1, "added")], ["k"])


PY_PLAIN = "import functools\n\n\ndef f():\n    return 1\n\n\nclass C:\n    x: int = 0\n"
# `f` and `C` gain a decorator each
PY_DECORATED = PY_PLAIN.replace("def f", "@functools.cache\ndef f").replace(
    "class C", "@dataclass\nclass C"
)


async def test_a_decorator_is_a_line_of_the_definition_below_it_on_either_side(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The PR decorates `f` and `C`. Open, each decorator is a line the diff adds above
    the head's `def` or `class`; merged and read from the merge commit, a line it removes
    above the index's. Either way `f` holds its decorator, and `C` holds its own: the class
    is touched, and a line of a class body is in no function."""
    git_dir, base, merge, diff = _commits(tmp_path, "src/m.py", PY_PLAIN, PY_DECORATED)
    assert "+@functools.cache\n def f():" in diff and "+@dataclass\n class C:" in diff
    touched = ["src.m::f", "src.m::C"]
    assert await _open("src/m.py", PY_PLAIN, PY_DECORATED, diff) == ([(9, 9, "added")], touched)
    merged = await _merged(monkeypatch, git_dir, base, "src/m.py", PY_DECORATED, diff)
    assert merged == ([(9, 9, "removed")], touched)


async def test_a_new_side_not_read_places_no_line(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A changed source file the overlay did not parse, or one `code.impact` leaves out at
    the new side's commit as every build does (past the ingest's size cap, absent from the
    mirror), is named unread, and every line the diff adds there is in no function. A git
    call that raised is a failed read too, which a later call may read."""
    from server.code.app.index import gitrepo
    from server.settings import settings

    git_dir, parent, _, diff = _commits(tmp_path, "src/m.py", PY_LONG, PY_SHORT)
    rows = _rows("src/m.py", PY_SHORT)
    repo = _Repo(rows)
    _, _, changes = _parse_unified_diff_full(reversed_diff(diff))
    overlay = po.PrOverlay(pr_number=7, head_sha="h" * 40)
    unread = ({}, ["src/m.py"], False)
    assert await impact._new_side(repo, ORG, NS, changes, rows, overlay, "") == unread
    _mirror(monkeypatch, git_dir)
    assert await impact._new_side(repo, ORG, NS, changes, rows, None, "0" * 40) == unread
    with monkeypatch.context() as m:
        m.setattr(settings, "code_ingest_max_file_bytes", 8)
        assert await impact._new_side(repo, ORG, NS, changes, rows, None, parent) == unread

    async def raises(*a: Any, **k: Any) -> bytes:
        raise gitrepo.GitError("git cat-file src/m.py timed out")

    monkeypatch.setattr(gitrepo, "show_file", raises)
    failed = ({}, ["src/m.py"], True)
    assert await impact._new_side(repo, ORG, NS, changes, rows, None, parent) == failed
    missed = place_lines(rows, changes, new_side={}).unmapped
    assert missed["src/m.py"] == [(6, 6, "added"), (9, 9, "added")]


async def test_with_a_new_side_read_the_count_holds_no_run_of_a_hunk_with_lines(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """code.test_gate's count of changed lines in no definition reads the old side: a
    constant an open PR inserts between two module-level functions counts 1. With the new
    side read, the count holds only the removed lines in no definition and the runs of
    hunks sent without their lines, so it is 0, and nothing reads it: `place_lines`
    places the constant in no function, its blank lines aside."""
    base = "def f():\n    return 1\n\n\ndef g():\n    return 2\n"
    head = "def f():\n    return 1\n\n\nX = 1\n\n\ndef g():\n    return 2\n"
    git_dir, _, sha, diff = _commits(tmp_path, "src/m.py", base, head)
    rows = _rows("src/m.py", base)
    _, _, changes = _parse_unified_diff_full(diff)
    _mirror(monkeypatch, git_dir)
    side, unread, failed = await impact._new_side(_Repo(rows), ORG, NS, changes, rows, None, sha)
    assert (unread, failed) == ([], False)
    assert _touched_rows_for_diff(rows, changes) == ([], [], 1)
    assert _touched_rows_for_diff(rows, changes, new_side=side) == ([], [], 0)
    assert place_lines(rows, changes, new_side=side).unmapped["src/m.py"] == [(5, 5, "added")]


async def test_a_parse_past_its_window_is_a_failed_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The parent's files are parsed one at a time on the overlay's parse pool: a parse
    still running a parse deadline after the window, and every file whose parse cannot
    start in it, are unread and failed."""
    import asyncio
    import threading

    from server.settings import settings

    other = "src/n.py"
    git_dir, parent, _, diff = _commits(tmp_path, "src/m.py", PY_LONG, PY_SHORT)
    _git(tmp_path, "checkout", "-q", parent)
    (tmp_path / other).write_text(PY_LONG)
    _git(tmp_path, "add", other)
    _git(tmp_path, "commit", "-qm", "other")
    parent = _git(tmp_path, "rev-parse", "HEAD").strip()
    diff += diff.replace("src/m.py", other)
    _mirror(monkeypatch, git_dir)
    po.reset_cache_for_tests()
    monkeypatch.setattr(settings, "code_pr_overlay_parse_window_s", 0.2)
    monkeypatch.setattr(settings, "code_parse_timeout_s", 0.1)
    release = threading.Event()
    real = po._parsed_facts

    def slow(path: str, source: bytes) -> Any:
        release.wait(5)
        return real(path, source)

    monkeypatch.setattr(po, "_parsed_facts", slow)
    rows = _rows("src/m.py", PY_SHORT) + _rows(other, PY_SHORT)
    _, _, changes = _parse_unified_diff_full(reversed_diff(diff))
    try:
        got = await impact._new_side(_Repo(rows), ORG, NS, changes, rows, None, parent)
    finally:
        release.set()
        # The parse the window gave up on still runs, and stores its facts when it ends:
        # the pool's one thread finishes it before a job sent after it, so no later test
        # reads this test's parse from the cache.
        await asyncio.wrap_future(po._PARSE_POOL.submit(lambda: None))
        await asyncio.sleep(0)
        po.reset_cache_for_tests()
    assert got == ({}, ["src/m.py", other], True)


@pytest.mark.parametrize("timed_out", [False, True])
async def test_a_parse_at_the_parent_that_failed_is_unread_not_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, timed_out: bool
) -> None:
    """A parse of the parent's file that raised or ran past its limits fails the same way
    for the same file, so it is unread, as the overlay leaves such a file out of
    `PrOverlay.parsed`, and no failed read a later call may make."""
    git_dir, parent, _, diff = _commits(tmp_path, "src/m.py", PY_LONG, PY_SHORT)
    _mirror(monkeypatch, git_dir)
    po.reset_cache_for_tests()
    monkeypatch.setattr(
        po,
        "_parsed_facts",
        lambda path, source: (None, po._Facts((), frozenset(), timed_out, True)),
    )
    rows = _rows("src/m.py", PY_SHORT)
    _, _, changes = _parse_unified_diff_full(reversed_diff(diff))
    got = await impact._new_side(_Repo(rows), ORG, NS, changes, rows, None, parent)
    assert got == ({}, ["src/m.py"], False)


async def test_a_parse_at_the_parent_that_could_not_run_is_a_failed_read(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A parse process that did not answer, was killed twice or did not start says
    nothing of the file: the file is unread and the read failed, so the brief is not
    stored, and the per-file cache keeps nothing, so a later read parses it again."""
    from server.code.domain.extract import bounded_parse

    git_dir, parent, _, diff = _commits(tmp_path, "src/m.py", PY_LONG, PY_SHORT)
    _mirror(monkeypatch, git_dir)
    po.reset_cache_for_tests()

    rows = _rows("src/m.py", PY_SHORT)

    def silent(*args: Any) -> None:
        raise bounded_parse.ParseTimeout("the parse process did not answer", ran=False)

    monkeypatch.setattr(bounded_parse, "_check_in_child", silent)
    _, _, changes = _parse_unified_diff_full(reversed_diff(diff))
    got = await impact._new_side(_Repo(rows), ORG, NS, changes, rows, None, parent)
    assert got == ({}, ["src/m.py"], True)
    assert po._FILE_FACTS.get(("src/m.py", po._digest(PY_LONG.encode()))) is None


async def test_a_parse_that_failed_is_kept_and_one_that_could_not_run_is_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A parse that raised or ran past its limits fails the same way for the same content,
    so the per-file cache keeps it and the next read parses nothing. A parse that could
    not run here is no result: it is not kept, and the next read parses the file again."""
    import time

    po.reset_cache_for_tests()
    calls: list[str] = []

    def parse(path: str, source: bytes) -> Any:
        calls.append(path)
        # first the parse process could not run, then the parse runs past its limits
        return None if len(calls) == 1 else (None, po._Facts((), frozenset(), True, True))

    monkeypatch.setattr(po, "_parsed_facts", parse)
    reads = [
        await po.parse_symbols(ORG, NS, "src/m.py", PY_SHORT.encode(), time.monotonic() + 5)
        for _ in range(3)
    ]
    assert reads == [None, ((), True), ((), True)]
    assert calls == ["src/m.py", "src/m.py"]


ANON = "namespace DB\n{\nnamespace\n{\nint check(int a)\n{\n    return a;\n}\n}\n}\n"
# `check` gains a statement
ANON_LONG = ANON.replace("    return a;", "    a += 1;\n    return a;")
ANON_QN = "DB::$anonymous_namespace_src/a.cpp::check"


def _both_tiers(path: str, source: str) -> list[dict[str, Any]]:
    """The index of `source` with the compiler tier too, which names `check` under its
    file's anonymous namespace where the parser names it `DB::check`."""
    rows = _rows(path, source)
    compiled = [
        {**r, "symbol_id": "c-check", "qualified_name": ANON_QN, "end_line": r["start_line"]}
        | {"tier": "scip"}
        for r in rows
    ]
    return rows + compiled


async def test_an_open_prs_line_in_a_compiler_named_function_is_that_functions(
    tmp_path: Path,
) -> None:
    """The index serves `check` by its compiler name and the overlay parses `DB::check`:
    the PR's line pairs through the parser tier's row, which the served row carries."""
    _, _, _, diff = _commits(tmp_path, "src/a.cpp", ANON, ANON_LONG)
    index = _both_tiers("src/a.cpp", ANON)
    assert await _open("src/a.cpp", ANON, ANON_LONG, diff, index) == ([], [ANON_QN])


async def test_a_merged_prs_line_in_a_compiler_named_function_is_that_functions(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The merged PR removes that statement: the parent's parse names `check` as the
    parser tier of the merge commit does."""
    git_dir, parent, _, diff = _commits(tmp_path, "src/a.cpp", ANON_LONG, ANON)
    index = _both_tiers("src/a.cpp", ANON)
    got = await _merged(monkeypatch, git_dir, parent, "src/a.cpp", ANON, diff, index)
    assert got == ([], [ANON_QN])


OVERLOADS = "int f(int a)\n{\n    return a;\n}\n\nint f(double a)\n{\n    return 2;\n}\n"


async def test_a_merged_prs_deleted_overload_explains_none_of_its_lines(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The merged PR deletes `f(double)` and keeps `f(int)`: at the parent `f` is named
    twice and in the merge commit once, so neither pairs, and the lines the reversed diff
    adds are in no function."""
    one = OVERLOADS.split("\n\n")[0] + "\n"
    git_dir, parent, _, diff = _commits(tmp_path, "src/o.cpp", OVERLOADS, one)
    got = await _merged(monkeypatch, git_dir, parent, "src/o.cpp", one, diff)
    assert got == ([(6, 6, "added"), (7, 7, "added"), (8, 8, "added"), (9, 9, "added")], [])


async def test_an_open_prs_line_in_an_overload_is_that_overloads(tmp_path: Path) -> None:
    """Both sides name `f` twice: they pair in line order, so the statement the PR adds
    to the second is the second's."""
    head = OVERLOADS.replace("    return 2;", "    a += 1;\n    return 2;")
    _, _, _, diff = _commits(tmp_path, "src/o.cpp", OVERLOADS, head)
    got = await _open("src/o.cpp", OVERLOADS, head, diff, key="symbol_id")
    assert got == ([], ["s-f@6"])


def test_a_replacing_hunk_sent_without_its_lines_adds_its_new_range() -> None:
    """A hunk with its header alone that replaces lines of a function adds the lines of
    its new range, which nothing places, with or without a new side."""
    diff = "--- a/src/a.cpp\n+++ b/src/a.cpp\n@@ -3,2 +3,4 @@\n"
    _, _, changes = _parse_unified_diff_full(diff)
    rows = _rows("src/a.cpp", CPP_LONG)
    for new_side in (None, {"src/a.cpp": [(1, 5, "s-f@1")]}):
        assert place_lines(rows, changes, new_side=new_side).unmapped == {
            "src/a.cpp": [(3, 6, "added")]
        }


def test_placing_a_run_of_alternating_lines_costs_time_linear_in_it() -> None:
    """One hunk of n lines that alternate between context and an inserted line, in a file
    the index holds no definition of: each line is placed by bisection, once."""
    from tests.unit.code_fixtures import grows_linearly

    def run(n: int) -> None:
        body = "".join(" x\n+y\n" for _ in range(n // 2))
        diff = f"--- a/src/a.cpp\n+++ b/src/a.cpp\n@@ -1,{n // 2} +1,{n} @@\n{body}"
        _, _, changes = _parse_unified_diff_full(diff)
        assert (
            len(place_lines([], changes, new_side={"src/a.cpp": []}).unmapped["src/a.cpp"])
            == n // 2
        )

    grows_linearly(run, 7_500, 30_000)


@pytest.mark.parametrize("path", ['src/say"hi".cpp', "src/a\tb.cpp"])
async def test_a_drifted_path_git_would_quote_is_named(tmp_path: Path, path: str) -> None:
    """A changed file whose path holds a quote or a tab differs between the diff's old
    side and the commit the rows are at: the drift read takes git's names unquoted."""
    from server.code.app.index.review_brief_build import _drift

    git_dir, first, second, _ = _commits(tmp_path, path, "int a;\n", "int b;\n")
    assert await _drift(git_dir, first, second, [path], ("src/",)) == ((path,), "")


CPP_PLAIN = "int f()\n{\n    return 1;\n}\n"
# the PR documents `f` with line comments, changes its body and adds a global: the one
# line outside `f` that is code
CPP_DOCUMENTED = (
    "/// Returns two.\n/// Always.\n//\n// see below\nint f()\n{\n    return 2;\n}\n\n"
    "int counter = 0;\n"
)


async def test_a_comment_outside_a_function_is_no_change(tmp_path: Path) -> None:
    """Line comments the PR adds change nothing the program does: the one line the diff
    leaves in no function is the global it adds."""
    _, _, _, diff = _commits(tmp_path, "src/f.cpp", CPP_PLAIN, CPP_DOCUMENTED)
    missed, touched = await _open("src/f.cpp", CPP_PLAIN, CPP_DOCUMENTED, diff)
    assert (missed, touched) == ([(10, 10, "added")], ["f"])


@pytest.mark.parametrize(
    ("text", "path", "inert"),
    [
        ("   ", "src/a.go", True),
        ("// note", "src/a.go", False),
        ("// note", "src/a.cpp", True),
        ("// note \\", "src/a.cpp", False),
        ("// what??/", "src/a.cpp", False),
        ("\u00a0// note", "src/a.cpp", False),
        ("\u00a0# note", "src/m.py", False),
        ("// a */ b", "src/a.cpp", False),
        ("/* one */", "src/a.h", False),
        ("/**/", "src/a.h", False),
        ("// see /* there", "src/a.cpp", False),
        ("/* open", "src/a.cpp", False),
        ("*/", "src/a.cpp", False),
        ("/* a */ int x = 1;", "src/a.cpp", False),
        ("/* max_size */ 200, /* bytes */", "src/a.cpp", False),
        ("  *", "src/a.cpp", False),
        ("  * the step per call", "src/a.cpp", True),
        ("  * @param step the step", "src/a.cpp", True),
        ("  * the step per call */", "src/a.cpp", False),
        ("        * factor", "src/a.cpp", False),
        ("        * sizeof(UInt64)", "src/a.cpp", False),
        ("        * a + b", "src/a.cpp", False),
        ("    * factor, max_rows);", "src/a.cpp", False),
        ("    * sizeof value", "src/a.cpp", False),
        ("    * co_await next_value", "src/a.cpp", False),
        ("    * new row", "src/a.cpp", False),
        ("    * delete row", "src/a.cpp", False),
        ("    * NONNULL ptr", "src/a.h", False),
        ("// note\rint g = 1;", "src/a.cpp", False),
        ("  * @brief x\r#define FOO 1", "src/a.cpp", False),
        ("    * const foo", "src/a.h", False),
        ("    * p alignas", "src/a.h", False),
        ("    * p asm", "src/a.h", False),
        ("    * operator int", "src/a.h", False),
        ("    * not flag", "src/a.cpp", False),
        ("    * a and-b", "src/a.cpp", False),
        ("    * a or'c'", "src/a.cpp", False),
        ("  * a B-tree's root", "src/a.cpp", True),
        ("    * volatile foo", "src/a.h", False),
        ("  * @param MAX_ROWS the cap", "src/a.cpp", True),
        ("  * @brief new row", "src/a.cpp", True),
        ("  * \\brief the step", "src/a.cpp", True),
        ("    * buf unused;", "src/a.h", False),
        ("    * buf unused,", "src/a.h", False),
        ("    * \\U000003C0", "src/a.cpp", False),
        ("    * limits. rows", "src/a.cpp", False),
        ("    * NONNULL g_foo", "src/a.h", False),
        ("    * MAYBE_UNUSED value", "src/a.h", False),
        ("    * restrict p", "src/a.h", False),
        ("    * value MAYBE_UNUSED", "src/a.h", False),
        ("  * @note a*\\", "src/a.cpp", False),
        ("  * A row per call", "src/a.cpp", True),
        ("    * \\u03C0", "src/a.cpp", False),
        ("    * \\N{GREEK SMALL LETTER PI}", "src/a.cpp", False),
        ("    * \\u{3C0}", "src/a.cpp", False),
        ("    * rows and flag", "src/a.cpp", False),
        ("  * @return the rows, as read.", "src/a.cpp", True),
        ("    * rhs;", "src/a.cpp", False),
        ("*this = other;", "src/a.cpp", False),
        ("}", "src/a.cpp", False),
        ("}  // namespace DB", "src/a.cpp", False),
        ("namespace DB", "src/a.cpp", False),
        ("using namespace std;", "src/a.cpp", False),
        ("public:", "src/a.h", False),
        ("#include <vector>", "src/a.h", False),
        ("#define LIMIT 3", "src/a.h", False),
        # a Python `#` line may sit inside a module's string
        ("# a comment", "src/m.py", False),
        ("RETRIES = 3  # a comment", "src/m.py", False),
        ("# a comment", "src/run.sh", False),
        ("", "src/run.sh", True),
    ],
)
def test_a_line_alone_is_inert_only_when_blank_or_an_exempt_cpp_comment(
    text: str, path: str, inert: bool
) -> None:
    none: frozenset[int] = frozenset()
    assert inert_lines({3: text}, path, continued=none, unseen=none) == ({3} if inert else set())


def test_a_comment_below_a_line_that_continues_is_a_change() -> None:
    """A comment or a blank line put below or taken from below an unchanged `M(a) \\`
    (or `??/`) moves where the macro ends, in C++ and in Python a statement: the hunk
    shows that line above the run. With no context the line above is not shown, so a
    comment starting the run, or below only blank lines of it, may sit below such a line;
    one at the top of the file has none above it. A blank line there stays exempt."""
    cpp = "@@ -1,3 +1,4 @@\n #define LIST(M) \\\n     M(a) \\\n+    // note\n     M(b)\n"
    py = "@@ -3,2 +3,3 @@\n x = a + \\\n+\n     b\n"
    trigraph = "@@ -1,2 +1,3 @@\n #define LIST(M) ??/\n+// note\n     M(b)\n"
    spaced = "@@ -1,2 +1,3 @@\n #define LIST(M) \\ \n+// note\n     M(b)\n"
    removed = "@@ -1,4 +1,3 @@\n #define LIST(M) \\\n     M(a) \\\n-    // note\n     M(b)\n"
    bare = "@@ -2,0 +3 @@\n+    // note\n"
    bare_blank = "@@ -2,0 +3,2 @@\n+\n+    // note\n"
    bare_removed = "@@ -3 +2,0 @@\n-    // note\n"
    bare_blank_removed = "@@ -2,2 +1,0 @@\n-\n-// c\n"
    cases = (
        ("src/l.cpp", cpp, (3, 3, "added")),
        ("src/l.py", py, (4, 4, "added")),
        ("src/l.cpp", trigraph, (2, 2, "added")),
        ("src/l.cpp", spaced, (2, 2, "added")),
        ("src/l.cpp", removed, (3, 3, "removed")),
        ("src/l.cpp", bare, (3, 3, "added")),
        ("src/l.cpp", bare_removed, (3, 3, "removed")),
        ("src/l.cpp", bare_blank, (4, 4, "added")),
        ("src/l.cpp", bare_blank_removed, (3, 3, "removed")),
        ("src/l.cpp", cpp.replace("// note", ""), (3, 3, "added")),
    )
    for path, hunk, line in cases:
        _, _, changes = _parse_unified_diff_full(f"--- a/{path}\n+++ b/{path}\n{hunk}")
        assert place_lines([], changes).unmapped[path] == [line]
    # a changed `\\` line directly above a changed comment or blank line, on either side
    for sign, head, side in (("+", "-1 +1,3", "added"), ("-", "-1,3 +1", "removed")):
        for end, below in (("\\", "// note"), ("\\", ""), ("\\ ", "// note")):
            hunk = f"@@ {head} @@\n int a;\n{sign}#define LIST(M) {end}\n{sign}{below}\n"
            _, _, changes = _parse_unified_diff_full(f"--- a/src/l.cpp\n+++ b/src/l.cpp\n{hunk}")
            want = [(2, 2, side), (3, 3, side)]
            assert place_lines([], changes).unmapped["src/l.cpp"] == want, (sign, end, below)
    # with no `\\` above, a comment is no change
    shown = "@@ -1,2 +1,3 @@\n int a;\n+// note\n int b;\n"
    _, _, changes = _parse_unified_diff_full(f"--- a/src/l.cpp\n+++ b/src/l.cpp\n{shown}")
    assert place_lines([], changes).unmapped == {}
    # at the top of the file no line is above the run
    for top in ("@@ -0,0 +1,2 @@\n+\n+// note\n", "@@ -1 +0,0 @@\n-// note\n"):
        _, _, changes = _parse_unified_diff_full(f"--- a/src/l.cpp\n+++ b/src/l.cpp\n{top}")
        assert place_lines([], changes).unmapped == {}, top


def test_a_line_comment_removed_from_a_class_body_is_no_change_and_a_block_one_is() -> None:
    """A `//` line taken out of a class body changes nothing; a `/* */` one can end a
    block comment the diff leaves as it was, so it stays a change."""
    for comment, want in (
        ("// the step", {}),
        ("/* the step */", {"src/s.h": [(3, 3, "removed")]}),
    ):
        source = f"class S\n{{\n    {comment}\n    int a;\n}};\n"
        hunk = f"@@ -2,2 +2 @@\n {{\n-    {comment}\n"
        _, _, changes = _parse_unified_diff_full(f"--- a/src/s.h\n+++ b/src/s.h\n{hunk}")
        assert place_lines(_rows("src/s.h", source), changes).unmapped == want, comment


def test_a_blank_shell_line_on_the_first_line_is_a_change() -> None:
    """A blank line put above an interpreter line, or taken from above it, moves it off or
    onto the line it is read on."""
    for hunk, line in (
        ("@@ -0,0 +1 @@\n+\n", (1, 1, "added")),
        ("@@ -1 +0,0 @@\n-\n", (1, 1, "removed")),
    ):
        _, _, changes = _parse_unified_diff_full(f"--- a/src/run.sh\n+++ b/src/run.sh\n{hunk}")
        assert place_lines([], changes).unmapped == {"src/run.sh": [line]}, hunk


def test_a_python_blank_line_on_the_first_two_lines_is_a_change() -> None:
    """A blank line put below an interpreter line, or taken from above an encoding
    cookie, moves it off the lines Python reads it on; below them a blank line is no
    change. A `#` line is a change anywhere: it may sit inside a module's string."""
    blank_below_shebang = "@@ -1 +1,2 @@\n #!/usr/bin/env python3\n+\n"
    above_cookie = "@@ -1,3 +1,2 @@\n #!/usr/bin/env python3\n-\n # -*- coding: latin-1 -*-\n"
    below = "@@ -2 +2,2 @@\n # -*- coding: latin-1 -*-\n+\n"
    in_a_string = '@@ -3,3 +3,3 @@\n PROMPT = """\n-# Role\n+# Task\n """\n'
    cases = (
        (blank_below_shebang, [(2, 2, "added")]),
        ("@@ -0,0 +1 @@\n+\n", [(1, 1, "added")]),
        (above_cookie, [(2, 2, "removed")]),
        (below, None),
        (in_a_string, [(4, 4, "removed"), (4, 4, "added")]),
    )
    for hunk, want in cases:
        _, _, changes = _parse_unified_diff_full(f"--- a/src/m.py\n+++ b/src/m.py\n{hunk}")
        assert place_lines([], changes).unmapped.get("src/m.py") == want


def test_a_line_holding_a_comment_delimiter_is_a_change() -> None:
    """A changed line holding `/*` or `*/` can end a block comment the diff leaves as it
    was, whose opener the hunk need not show, and so turn the code below it on or off:
    a `/**/` put in or taken out below such a comment's body is a change, and so is each
    delimiter line of a doc comment the PR adds. Prose the diff changes inside a block
    comment it leaves open is no change."""
    inside = "@@ -2,3 +2,4 @@\n /* disabled\n int b();\n+/**/\n int e();\n"
    taken_out = "@@ -2,4 +2,3 @@\n int a;\n int b();\n-/**/\n int e();\n"
    doc = "@@ -1 +1,4 @@\n int a;\n+/** Doc.\n+  * More of it.\n+  */\n"
    prose = "@@ -1,3 +1,3 @@\n /** Doc.\n-  * More of it.\n+  * Most of it.\n  */\n"
    cases = (
        (inside, [(4, 4, "added")]),
        (taken_out, [(4, 4, "removed")]),
        (doc, [(2, 2, "added"), (4, 4, "added")]),
        (prose, None),
    )
    for hunk, want in cases:
        _, _, changes = _parse_unified_diff_full(f"--- a/src/w.cpp\n+++ b/src/w.cpp\n{hunk}")
        assert place_lines([], changes).unmapped.get("src/w.cpp") == want, hunk


WIDGET_H = (
    "#pragma once\n\nnamespace ui\n{\n\nclass Widget\n{\npublic:\n    int width() const;\n"
    "    void resize(int w);\n\nprivate:\n    int w = 0;\n};\n\nint area(const Widget & x);\n\n}\n"
)
WIDGET_CPP = (
    '#include "widget.h"\n\nnamespace ui\n{\n\nint Widget::width() const\n{\n    return w;\n}\n\n'
    "void Widget::resize(int value)\n{\n    w = value;\n}\n\n"
    "int area(const Widget & x)\n{\n    return x.width();\n}\n\n}\n"
)
# a registration function, declared in a header of its own name and defined in the file
# of what it registers
REGISTER_H = "#pragma once\n\nnamespace ui\n{\nvoid registerWidgets();\n}\n"
REGISTER_CPP = "namespace ui\n{\nvoid registerWidgets()\n{\n    add<Widget>();\n}\n}\n"


def _structs(path: str, source: str) -> list[dict[str, Any]]:
    """The struct rows the index holds of `source` at `path`, which code.impact reads
    for placement alone."""
    pf, error = parse_for_ingest(path, source.encode())
    assert pf is not None and not error
    return [
        {
            "symbol_id": f"s-{s.qualified_name}@{s.start_line}",
            "path": path,
            "qualified_name": s.qualified_name,
            "start_line": s.start_line,
            "end_line": s.end_line,
            "kind": "struct",
            "tier": "treesitter",
        }
        for s in pf.symbols
        if s.kind == "struct"
    ]


def _widget_rows() -> list[dict[str, Any]]:
    return [
        *_rows("src/ui/widget.h", WIDGET_H),
        *_rows("src/ui/widget.cpp", WIDGET_CPP),
        *_rows("src/ui/register.h", REGISTER_H),
        *_rows("src/ui/widgets.cpp", REGISTER_CPP),
    ]


def _place_header(
    tmp: Path,
    path: str,
    before: str,
    after: str,
    rows: list[dict[str, Any]] | None = None,
    added: list[dict[str, Any]] | None = None,
    placing: bool = True,
) -> tuple[list[tuple[int, int, str]] | None, list[str]]:
    """(the lines git's diff of `path` from `before` to `after` leaves unmapped, the
    qualified names of the rows its other lines are placed on), the index holding the
    widget files (`rows`) and the new side parsed from `after`."""
    from server.code.app.symbol.diff import paired_extents

    *_, diff = _commits(tmp, path, before, after)
    _, _, changes = _parse_unified_diff_full(diff)
    rows = _widget_rows() if rows is None else rows
    head = _rows(path, after)
    functions = [
        (r["start_line"], r["end_line"], r["qualified_name"], "")
        for r in head
        if r["kind"] != "class"
    ]
    here = [r for r in rows if r["path"] == path]
    side = {path: paired_extents(functions, [r for r in here if r["kind"] != "class"], here)}
    placement = place_lines(rows, changes, new_side=side, added_functions=added, placing=placing)
    return placement.unmapped.get(path), sorted(r["qualified_name"] for r in placement.rows)


@pytest.mark.parametrize(
    ("old", "new", "placed"),
    [
        # a member and a changed default
        ("    int w = 0;\n", "    int w = 0;\n    int h = 0;\n", ["ui::Widget"]),
        ("    int w = 0;\n", "    int w = 1;\n", ["ui::Widget"]),
        # a static constant is the class's member like any other: the brief claims the
        # definition a change sits in, not the code that reads it
        (
            "    int w = 0;\n",
            "    int w = 0;\n    static constexpr int limit = 4;\n",
            ["ui::Widget"],
        ),
        # a prototype of a function the index holds, with a trailing comment too
        (
            "    void resize(int w);\n",
            "    void resize(int w, int h);\n",
            ["ui::Widget", "ui::Widget::resize"],
        ),
        (
            "    void resize(int w);\n",
            "    void resize(int w = 1); // in px\n",
            ["ui::Widget", "ui::Widget::resize"],
        ),
        # a prototype at file scope, of the function the file of the same stem defines
        (
            "int area(const Widget & x);\n",
            "int area(const Widget & x, int scale = 1);\n",
            ["ui::area"],
        ),
    ],
)
def test_a_member_line_or_a_prototype_is_placed_on_what_it_declares(
    tmp_path: Path, old: str, new: str, placed: list[str]
) -> None:
    """A C++ line of a class body outside every method is placed on the class, and a
    prototype also on the function it declares when the diff's files hold it; a
    prototype at file scope on the function of its name in the same file or one of the
    same stem. Each side of the diff is placed: the old line on the index's class, the
    new line where its run sits there. No line is left unmapped."""
    path = "src/ui/widget.h"
    assert old in WIDGET_H
    assert _place_header(tmp_path, path, WIDGET_H, WIDGET_H.replace(old, new)) == (None, placed)


@pytest.mark.parametrize(
    ("old", "new"),
    [
        # lines that shape a scope: an access specifier, a `using` and a `friend`
        # declaration, a nested class's head, braces, a preprocessor line
        ("    int w = 0;\n", "    int w = 0;\nprotected:\n"),
        ("    int w = 0;\n", "    int w = 0;\n    using Base::resize;\n"),
        ("    int w = 0;\n", "    int w = 0;\n    friend class Painter;\n"),
        ("    int w = 0;\n", "    int w = 0;\n    struct Size\n    {\n    };\n"),
        ("    int w = 0;\n", "    int w = 0;\n#if WITH_HEIGHT\n    int h = 0;\n#endif\n"),
        # a statement of a method the parser did not read, a comment delimiter, a member
        # a macro continues
        ("    int w = 0;\n", "    int w = 0;\n    return w;\n"),
        ("    int w = 0;\n", "    int w = 0; /* px */\n"),
        ("    int w = 0;\n", "    int w = 0;\n#define FIELD(x) \\\n    int x;\n"),
        # at file scope: a constant, which the index links to no reader, an include, and
        # a prototype of a function no file of the diff of its stem defines
        ("int area(const Widget & x);\n", "int area(const Widget & x);\nconst int limit = 4;\n"),
        ("#pragma once\n", "#pragma once\n#include <vector>\n"),
        ("int area(const Widget & x);\n", "int area(const Widget & x);\nint perimeter(int w);\n"),
        # file-scope lines a struct's body holds too (the index serves no struct row the
        # brief reads): a prototype made virtual, an override, a friend
        ("int area(const Widget & x);\n", "virtual int area(const Widget & x);\n"),
        ("int area(const Widget & x);\n", "int area(const Widget & x) override;\n"),
        ("int area(const Widget & x);\n", "friend int area(const Widget & x);\n"),
        # a constant built by a constructor, which reads as no prototype
        (
            "int area(const Widget & x);\n",
            'int area(const Widget & x);\nstatic const std::regex pattern("^a+$");\n',
        ),
        # scope text after a member on one line, a base clause, a macro call, a raw
        # string's opener and a quote no literal closes
        ("    int w = 0;\n", "    int w = 0; using Base::resize;\n"),
        ("    int w = 0;\n", "    int w = 0; private:\n"),
        ("    int w = 0;\n", "    int w = 0; }; struct Next {\n"),
        ("class Widget\n", "class Widget\n    : public Base\n"),
        ("    int w = 0;\n", "    int w = 0;\n    FRIEND_TEST(WidgetTest, Resize);\n"),
        ("    int w = 0;\n", "    int w = 0;\n    check(w);\n"),
        # a prototype of a function the diff's files do not define: what it declares
        # (its defaults, its parameters) reaches its callers, which no claim on the
        # class decides
        ("    int w = 0;\n", "    int w = 0;\n    bool empty() const;\n"),
        ("    int w = 0;\n", "    int w = 0;\n    bool empty() const; // cheap\n"),
        # a prototype the name read refuses (a braced default) may declare one all the same
        ("    void resize(int w);\n", "    void resize(Size s = {});\n"),
        # a prototype made virtual, which changes which function a call through a base
        # reaches, the lines of a prototype spread over lines (its head may be virtual),
        # a template head's parameter lines, a non-type one among them
        ("    void resize(int w);\n", "    virtual void resize(int w);\n"),
        ("    void resize(int w);\n", "    void resize(\n        int w);\n"),
        (
            "    void resize(int w);\n",
            "    virtual void resize(\n        // in pixels\n        int w,\n        int h) = 0;\n",
        ),
        (
            "    int width() const;\n",
            "    template <typename T,\n        int N = 4>\n    int width() const;\n",
        ),
        (
            "    int width() const;\n",
            "    template <\n        typename T,\n        typename U = int>\n    int width() const;\n",
        ),
        ("    int w = 0;\n", '    int w = 0;\n    const char * help = R"(\n'),
        ("    int w = 0;\n", '    int w = 0;\n    std::string s = "a" "b;\n'),
        # two declarations on one line: the second may be a prototype no claim decides
        ("    int w = 0;\n", "    int w = 0; void fill(int v = 1);\n"),
        ("    int w = 0;\n", "    int w = 0, fill(int);\n"),
        ("    void resize(int w);\n", "    void resize(int w); int fill(int v = 1);\n"),
    ],
)
def test_a_line_that_shapes_a_scope_or_names_no_definition_stays_unmapped(
    tmp_path: Path, old: str, new: str
) -> None:
    """A changed line outside every function that shapes a scope, or whose text names
    no definition the diff's files hold, stays a change in no definition, so the brief
    cannot settle on it."""
    path = "src/ui/widget.h"
    unmapped, _ = _place_header(tmp_path, path, WIDGET_H, WIDGET_H.replace(old, new))
    assert unmapped


def test_a_file_scope_prototype_is_placed_only_on_one_definition(tmp_path: Path) -> None:
    """A prototype at file scope whose name two definitions of its stem's file share
    under different qualified names is ambiguous and stays unmapped; a file of its stem
    in another directory, and a function the compiler tier names in an anonymous
    namespace, are no candidates; a registration function's is placed on it in
    whichever file defines it."""
    path = "src/ui/widget.h"
    changed = WIDGET_H.replace("x);\n", "x, int scale);\n")
    impl = "namespace ui::impl\n{\nint area(int x)\n{\n}\n}\n"
    # a free function at global scope beside `ui::area`: two qualified names
    two = "int area(int x)\n{\n}\n"
    anonymous = {
        **_rows("src/ui/widget.cpp", impl)[0],
        "qualified_name": "ui::$anonymous_namespace_src/ui/widget.cpp::area",
    }
    for sub, (other, want) in enumerate(
        (
            (_rows("src/ui/widget.cpp", two), [(16, 16, "removed"), (16, 16, "added")]),
            # a scope nothing in the diff's files shows to be a namespace may be a class,
            # whose method the prototype may declare: neither is a candidate
            (_rows("src/ui/widget.cpp", impl), [(16, 16, "removed"), (16, 16, "added")]),
            (_rows("src/ui/impl/widget.cpp", impl), None),
            ([anonymous], None),
        )
    ):
        (tmp_path / str(sub)).mkdir()
        rows = [*_widget_rows(), *other]
        got = _place_header(tmp_path / str(sub), path, WIDGET_H, changed, rows)
        assert got == (want, [] if want else ["ui::area"]), sub
    # a header and its source at the repository's root
    (tmp_path / "root").mkdir()
    rows = [*_rows("widget.h", WIDGET_H), *_rows("widget.cpp", WIDGET_CPP)]
    got = _place_header(tmp_path / "root", "widget.h", WIDGET_H, changed, rows)
    assert got == (None, ["ui::area"])
    # a scope inside a class (`ui::Widget::Parts`) is none of the namespaces a nested
    # type's row shows: a function in it may be a method
    nested = "namespace ui\n{\nint Widget::Parts::area(int x)\n{\n}\n}\n"
    parts = {
        **_rows("src/ui/widget.cpp", WIDGET_CPP)[0],
        "symbol_id": "s-parts",
        "qualified_name": "ui::Widget::Parts::Cell",
        "kind": "struct",
    }
    (tmp_path / "n").mkdir()
    rows = [*_rows(path, WIDGET_H), *_rows("src/ui/widget.cpp", nested), parts]
    got = _place_header(tmp_path / "n", path, WIDGET_H, changed, rows)
    assert got == ([(16, 16, "removed"), (16, 16, "added")], [])
    path = "src/ui/register.h"
    changed = REGISTER_H.replace("();", "(int flags);")
    (tmp_path / "r").mkdir()
    assert _place_header(tmp_path / "r", path, REGISTER_H, changed) == (
        None,
        ["ui::registerWidgets"],
    )


def test_a_prototype_is_placed_on_the_function_of_its_class_outside_tests(
    tmp_path: Path,
) -> None:
    """A prototype in a class body is placed on the function whose qualified name is the
    class's and its own, never on one of another class of that name or in a test file."""
    path = "src/ui/widget.h"
    others = [
        *_rows("src/ui/other.cpp", "namespace other\n{\nvoid Widget::resize(int v)\n{\n}\n}\n"),
        *_rows("tests/ui/widget.cpp", "namespace ui\n{\nvoid Widget::resize(int v)\n{\n}\n}\n"),
    ]
    assert {r["qualified_name"] for r in others} == {"other::Widget::resize", "ui::Widget::resize"}
    changed = WIDGET_H.replace("resize(int w);", "resize(int w, int h);")
    unmapped, placed = _place_header(tmp_path, path, WIDGET_H, changed, [*_widget_rows(), *others])
    assert (unmapped, placed) == (None, ["ui::Widget", "ui::Widget::resize"])


def test_a_prototype_is_placed_only_on_the_overload_of_its_parameter_types(
    tmp_path: Path,
) -> None:
    """A prototype is placed on the definition of its name whose parameter types are its
    own, or those of the prototype its run replaces (a changed signature): another
    overload's claim says nothing of it. One whose types match no definition the diff's
    files hold stays a change, in a class body and at file scope."""
    path = "src/ui/widget.h"
    before = WIDGET_H.replace(
        "    void resize(int w);\n",
        "    void resize(int w);\n    void resize(const Size & s)\n    {\n    }\n",
    )
    header = _rows(path, before)
    assert "ui::Widget::resize" in {r["qualified_name"] for r in header}
    for sub, (after, rows, want) in enumerate(
        (
            # a default changed on the overload the header does not define
            (
                before.replace("int w)", "int w = 1)"),
                [*header, *_rows("src/ui/widget.cpp", WIDGET_CPP)],
                None,
            ),
            (
                before.replace("int w)", "int w = 1)"),
                header,
                [(10, 10, "removed"), (10, 10, "added")],
            ),
            # the defined overload kept and another declared beside it in one run
            (
                before.replace(
                    "    void resize(int w);\n",
                    "    void resize(int w = 0);\n    void resize(long w);\n",
                ),
                [*header, *_rows("src/ui/widget.cpp", WIDGET_CPP)],
                [(11, 11, "added")],
            ),
            # an overload added beside the defined one
            (
                before.replace(
                    "    void resize(int w);\n",
                    "    void resize(int w);\n    void resize(long w);\n",
                ),
                [*header, *_rows("src/ui/widget.cpp", WIDGET_CPP)],
                [(11, 11, "added")],
            ),
            (
                before.replace("x);\n", "x);\nint area(const Widget & x, int k);\n"),
                [*header, *_rows("src/ui/widget.cpp", WIDGET_CPP)],
                [(20, 20, "added")],
            ),
        )
    ):
        (tmp_path / str(sub)).mkdir()
        unmapped, _ = _place_header(tmp_path / str(sub), path, before, after, rows)
        assert unmapped == want, sub


def test_a_compiler_row_is_matched_by_the_parser_signature_of_its_definition(
    tmp_path: Path,
) -> None:
    """The compiler tier names an overload by a hash (`(scip:...)`): a prototype is
    matched with the parser tier's parameter list of the same definition, by the parser
    row's id the collapsed row keeps in `tier_ids`, and with none known stays a change."""
    path = "src/ui/widget.h"
    after = WIDGET_H.replace("int w);", "int w = 1);")
    *_, diff = _commits(tmp_path, path, WIDGET_H, after)
    _, _, changes = _parse_unified_diff_full(diff)
    rows = _widget_rows()
    for r in rows:
        if r["qualified_name"] == "ui::Widget::resize":
            r["tier_ids"] = ["c-resize", r["symbol_id"]]
            parser = {r["symbol_id"]: r["signature"]}
            r.update(symbol_id="c-resize", signature="(scip:ab12)", tier="scip")
    for signatures, placed in ((parser, ["ui::Widget", "ui::Widget::resize"]), ({}, [])):
        got = place_lines(rows, changes, new_side={path: []}, signatures=signatures)
        assert sorted(r["qualified_name"] for r in got.rows) == placed


def test_no_line_is_placed_on_the_rows_of_a_held_file(tmp_path: Path) -> None:
    """A file in `held` (its rows may be an older parser's) places no line of its own and
    lends its rows to no other file's line: a prototype of the header is placed only
    while the source that defines it is not held, and stays a change otherwise."""
    path = "src/ui/widget.h"
    after = WIDGET_H.replace("int w);", "int w = 1);")
    *_, diff = _commits(tmp_path, path, WIDGET_H, after)
    _, _, changes = _parse_unified_diff_full(diff)
    for held, placed in (
        ((), ["ui::Widget", "ui::Widget::resize"]),
        (("src/ui/widget.cpp",), []),
        ((path,), []),
    ):
        got = place_lines(_widget_rows(), changes, new_side={path: []}, held=held)
        assert sorted(r["qualified_name"] for r in got.rows) == placed, held
        assert bool(got.unmapped) == bool(held), held


def test_a_test_files_class_shows_no_namespace(tmp_path: Path) -> None:
    """A file-scope prototype is placed on a free function only; a scope is known to be a
    namespace from the classes outside tests, as a test's functions are never read: a
    test's nested class `a::Outer::Inner` does not make `a::Outer::f` free."""
    path = "src/x.h"
    before = "#pragma once\n\nvoid f(int v);\n"
    after = before.replace("int v);", "int v = 0);")
    *_, diff = _commits(tmp_path, path, before, after)
    _, _, changes = _parse_unified_diff_full(diff)
    f = {
        "symbol_id": "sf",
        "path": "src/x.cpp",
        "qualified_name": "a::Outer::f",
        "name": "f",
        "signature": "(int v)",
        "start_line": 1,
        "end_line": 3,
        "kind": "method",
        "tier": "treesitter",
    }

    def inner(at: str) -> dict[str, Any]:
        q = "a::Outer::Inner"
        return {**f, "symbol_id": "si", "path": at, "qualified_name": q, "kind": "class"}

    placed = place_lines([f, inner("src/y.cpp")], changes, new_side={path: []})
    assert [r["qualified_name"] for r in placed.rows] == ["a::Outer::f"]
    got = place_lines([f, inner("tests/x_test.cpp")], changes, new_side={path: []})
    assert got.rows == [] and got.unmapped


def test_no_prototype_is_placed_while_a_file_is_held(tmp_path: Path) -> None:
    """A held file may lack a row the running parser writes, or hold one that makes a
    name ambiguous: a registration prototype names a function any file may define, so it
    is placed on the one definition of its name only while no file is held, whether or
    not the held file has rows."""
    path = "src/reg.h"
    before = "#pragma once\n\nvoid registerFoo(int x);\n"
    after = before.replace("int x);", "int x = 0);")
    *_, diff = _commits(tmp_path, path, before, after)
    _, _, changes = _parse_unified_diff_full(diff)

    def unit(ns: str) -> list[dict[str, Any]]:
        src = f"namespace {ns}\n{{\nclass Reg\n{{\n}};\nvoid registerFoo(int x)\n{{\n}}\n}}\n"
        return _rows(f"src/{ns}/foo.cpp", src)

    one = place_lines(unit("a"), changes, new_side={path: []})
    assert [r["qualified_name"] for r in one.rows] == ["a::registerFoo"]
    for held in (("src/z/helper.h",), ("src/a/foo.cpp",)):
        got = place_lines(unit("a"), changes, new_side={path: []}, held=held)
        assert got.rows == [] and got.unmapped, held
    for held in ((), ("src/b/foo.cpp",), ("src/a/foo.cpp",)):
        got = place_lines([*unit("a"), *unit("b")], changes, new_side={path: []}, held=held)
        assert got.rows == [] and got.unmapped, held


def test_a_prototype_in_a_class_with_no_row_is_not_placed_on_a_free_function(
    tmp_path: Path,
) -> None:
    """A class body the index holds no row of reads as file scope. A prototype there whose
    name the same-stem source defines both as a free function and as a method that is
    not known to be free may declare the method: it stays a change, and so it does when
    the method's class has a row. With the free function alone it is placed on it, as
    any file-scope prototype is."""
    path = "src/widget.h"
    before = "#pragma once\n\nclass Widget\n{\npublic:\n    int clamp(int v);\n};\n"
    after = before.replace("int v);", "int v = 0);")
    free = "int clamp(int v)\n{\n    return v;\n}\n"
    method = "\nint Widget::clamp(int v)\n{\n    return v;\n}\n"
    for sub, (cpp, want) in enumerate(
        (
            (free + method, ([(6, 6, "removed"), (6, 6, "added")], [])),
            (free, (None, ["clamp"])),
        )
    ):
        (tmp_path / str(sub)).mkdir()
        rows = _rows("src/widget.cpp", cpp)  # no row of the header
        assert _place_header(tmp_path / str(sub), path, before, after, rows) == want, sub
    # a method of a class the index holds leaves the name ambiguous all the same
    header = before + "int clamp(int value);\n"
    (tmp_path / "known").mkdir()
    rows = [*_rows(path, header), *_rows("src/widget.cpp", free + method)]
    changed = header.replace("int value);", "int value = 0);")
    assert _place_header(tmp_path / "known", path, header, changed, rows) == (
        [(8, 8, "removed"), (8, 8, "added")],
        [],
    )


def test_a_hidden_friend_body_is_the_friend_function_not_the_class(tmp_path: Path) -> None:
    """A friend defined in a class body is a function of the namespace with a row of its
    own: a line of its body is in that function, never a member of the class."""
    path = "src/ui/widget.h"
    before = WIDGET_H.replace(
        "private:\n",
        "    friend bool operator==(const Widget & a, const Widget & b)\n    {\n"
        "        int n = a.w;\n        return n == b.w;\n    }\n\nprivate:\n",
    )
    assert "ui::operator==" in {r["qualified_name"] for r in _rows(path, before)}
    after = before.replace("int n = a.w;", "int n = b.w;")
    rows = [*_rows(path, before), *_rows("src/ui/widget.cpp", WIDGET_CPP)]
    assert _place_header(tmp_path, path, before, after, rows) == (None, [])


def test_a_file_scope_prototype_is_not_placed_on_a_method(tmp_path: Path) -> None:
    """A free prototype whose only definition of its name in the diff's files is a method
    declares that method no more than any other: it stays a change, whether the diff's
    files hold the method's class (or struct) or not, as when a diff changes a source
    file alone and the class sits in its unchanged header."""
    path = "src/ui/widget.h"
    before = WIDGET_H.replace("int area(", "void draw(int scale = 1);\nint area(")
    after = before.replace("scale = 1", "scale = 2")
    # a method of a class, of a struct, and of a struct nested in a class whose row sits in
    # no file of the diff
    source = "namespace ui\n{\nstruct Calc\n{\n    void draw(int s);\n};\nvoid Calc::draw(int s)\n{\n}\n}\n"
    for sub, (cpp, structs) in enumerate(
        (
            ("namespace ui\n{\nvoid Widget::draw(int s)\n{\n}\n}\n", []),
            (source, _structs("src/ui/widget.cpp", source)),
            ("namespace ui\n{\nvoid Widget::Options::draw(int s)\n{\n}\n}\n", []),
        )
    ):
        rows = [*_rows(path, before), *_rows("src/ui/widget.cpp", cpp), *structs]
        (tmp_path / str(sub)).mkdir()
        got = _place_header(tmp_path / str(sub), path, before, after, rows)
        assert got == ([(16, 16, "removed"), (16, 16, "added")], []), sub
    # a source-only diff: the prototype and the method in `widget.cpp`, no class row
    source = "namespace ui\n{\nvoid draw(int scale = 1);\nvoid Widget::draw(int s)\n{\n}\n}\n"
    cpp = "src/ui/widget.cpp"
    (tmp_path / "cpp").mkdir()
    changed = source.replace("scale = 1", "scale = 2")
    got = _place_header(tmp_path / "cpp", cpp, source, changed, _rows(cpp, source))
    assert got == ([(3, 3, "removed"), (3, 3, "added")], [])


def test_reading_a_long_line_that_declares_nothing_costs_time_linear_in_it() -> None:
    """A changed line of many words and `*`s that is no declaration fails the member-line
    and prototype reads in time linear in its length: its words split one way."""
    from server.code.domain.index.cpp_members import declared_name, member_line, names_call
    from tests.unit.code_fixtures import grows_linearly

    def run(n: int) -> None:
        for text in ("a*" * n + "-1;", "a " * n + "-1;", "a&" * n + "("):
            assert not member_line(text) and not declared_name(text, in_class=True)
            names_call(text)

    grows_linearly(run, 2_000, 8_000)


def test_a_prototype_an_open_pr_adds_is_placed_on_the_function_it_adds(tmp_path: Path) -> None:
    """An open PR that adds a method adds its prototype to the class and its body to the
    source: the body is the overlay's added function, which the prototype declares, so
    the prototype is placed on the class and on it. Without it the line stays a change."""
    path = "src/ui/widget.h"
    after = WIDGET_H.replace("    int w = 0;\n", "    int w = 0;\n    void clear();\n")
    clear = {
        "symbol_id": "o-clear",
        "path": "src/ui/widget.cpp",
        "qualified_name": "ui::Widget::clear",
        "signature": "()",
        "kind": "function",
        "start_line": 30,
        "end_line": 32,
        "tier": "overlay",
        "via": "added",
    }
    (tmp_path / "a").mkdir()
    got = _place_header(tmp_path / "a", path, WIDGET_H, after, added=[clear])
    assert got == (None, ["ui::Widget", "ui::Widget::clear"])
    (tmp_path / "n").mkdir()
    assert _place_header(tmp_path / "n", path, WIDGET_H, after) == ([(14, 14, "added")], [])


def test_a_line_of_a_struct_body_stays_unmapped(tmp_path: Path) -> None:
    """A struct is a scope no claim is read for: a member or a prototype of a struct the
    index holds a row of stays a change, a struct nested in a class too. A statement in an
    inline method of a nested type is that method's line, never the outer class's."""
    path = "src/ui/pool.h"
    header = (
        "namespace ui\n{\nclass Pool\n{\npublic:\n    struct Options\n    {\n"
        "        int size = 0;\n        void reset();\n    };\n    void reset();\n"
        "    class Inner\n    {\n        void go()\n        {\n"
        "            int n = 0;\n        }\n    };\n};\n\n"
        "struct Stats\n{\n    int hits = 0;\n    void reset();\n};\n}\n"
    )
    source = (
        "namespace ui\n{\nvoid Pool::reset()\n{\n}\nvoid Pool::Options::reset()\n{\n}\n"
        "void Stats::reset()\n{\n}\n}\n"
    )
    rows = [*_rows(path, header), *_rows("src/ui/pool.cpp", source)]
    structs = _structs(path, header)
    assert {r["qualified_name"] for r in structs} == {"ui::Pool::Options", "ui::Stats"}
    for sub, (old, new, line) in enumerate(
        (
            ("        void reset();", "        void reset(bool hard = true);", 9),
            ("    void reset();\n};\n}", "    void reset(bool hard = true);\n};\n}", 24),
            ("    int hits = 0;", "    int hits = 1;", 23),
            ("        int size = 0;", "        int size = 4;", 8),
        )
    ):
        (tmp_path / str(sub)).mkdir()
        after = header.replace(old, new)
        assert after != header
        got = _place_header(tmp_path / str(sub), path, header, after, [*rows, *structs])
        assert got == ([(line, line, "removed"), (line, line, "added")], []), old
    (tmp_path / "stmt").mkdir()
    after = header.replace("int n = 0;", "int n = 1;")
    got = _place_header(tmp_path / "stmt", path, header, after, [*rows, *structs])
    assert got == (None, []), "a line the method ui::Pool::Inner::go holds"


def test_no_line_is_placed_when_the_rows_were_not_all_read(tmp_path: Path) -> None:
    """With `placing` off (code.impact read the diff's rows up to its limit) a member line
    stays a change: a row the read cut off may hold it."""
    changed = WIDGET_H.replace("int w = 0;", "int w = 1;")
    got = _place_header(tmp_path, "src/ui/widget.h", WIDGET_H, changed, placing=False)
    assert got == ([(13, 13, "removed"), (13, 13, "added")], [])


def test_a_member_of_a_nested_class_is_placed_on_the_nested_class(tmp_path: Path) -> None:
    """A member line of a class nested in a class body is the nested class's: a claim on
    the outer class does not decide it."""
    path = "src/ui/pool.h"
    header = (
        "namespace ui\n{\nclass Pool\n{\npublic:\n    class Inner\n    {\n"
        "        int n = 0;\n    };\n    int size = 0;\n};\n}\n"
    )
    for sub, (old, new, placed) in enumerate(
        (
            ("int n = 0;", "int n = 1;", ["ui::Pool::Inner"]),
            ("int size = 0;", "int size = 1;", ["ui::Pool"]),
        )
    ):
        (tmp_path / str(sub)).mkdir()
        got = _place_header(
            tmp_path / str(sub), path, header, header.replace(old, new), _rows(path, header)
        )
        assert got == (None, placed), old


def test_a_member_below_a_line_it_continues_stays_unmapped(tmp_path: Path) -> None:
    """A C++ prototype below a `virtual` or a template head alone on the line above is
    part of what that line starts: it stays a change."""
    path = "src/ui/widget.h"
    for sub, above in enumerate(("    virtual\n", "    template <typename T>\n")):
        before = WIDGET_H.replace("    void resize(int w);\n", f"{above}    void resize(int w);\n")
        after = before.replace("resize(int w);", "resize(int w, int h);")
        (tmp_path / str(sub)).mkdir()
        unmapped, placed = _place_header(tmp_path / str(sub), path, before, after)
        assert (unmapped, placed) == ([(11, 11, "removed"), (11, 11, "added")], []), above


def test_a_line_inside_a_python_decorator_stays_unmapped(tmp_path: Path) -> None:
    """A line of a decorator's arguments spread over lines sits above the method's `def`,
    where the method's row starts, so the rows put it in the class body: it is the
    method's, not a member of the class, and stays a change."""
    path = "src/app/conf.py"
    before = (
        'class Conf:\n    retries = 3\n\n    @validator(\n        "name",\n'
        '        mode="before",\n    )\n    def check(cls, v):\n        return v\n'
    )
    after = before.replace('"before"', '"after"')
    unmapped, placed = _place_header(tmp_path, path, before, after, _rows(path, before))
    assert (unmapped, placed) == ([(6, 6, "removed"), (6, 6, "added")], [])
    # a string the line above continues is an argument's, not a docstring
    joined = before.replace('"name",\n', 'reason="slow "\n        "name"\n')
    (tmp_path / "j").mkdir()
    after = joined.replace('"name"', '"names"')
    got = _place_header(tmp_path / "j", path, joined, after, _rows(path, joined))
    assert got == ([(6, 6, "removed"), (6, 6, "added")], [])
    # below a comment the brackets open above it are not known
    commented = before.replace('"name",\n', "# the field\n")
    (tmp_path / "c").mkdir()
    after = commented.replace('"before"', '"after"')
    got = _place_header(tmp_path / "c", path, commented, after, _rows(path, commented))
    assert got == ([(6, 6, "removed"), (6, 6, "added")], [])
    # a string below a dict key's `:` is the value's, not a docstring
    keyed = before.replace(
        '"name",\n', 'responses={\n            200:\n                "ok"\n        },\n'
    )
    (tmp_path / "k").mkdir()
    after = keyed.replace('"ok"', '"fine"')
    got = _place_header(tmp_path / "k", path, keyed, after, _rows(path, keyed))
    assert got == ([(7, 7, "removed"), (7, 7, "added")], [])
    # a `#` in a string of the line above starts no comment: that line ends with `,`
    hashed = before.replace('"name",', '"#name",').replace('mode="before",', 'mode="before"')
    (tmp_path / "h").mkdir()
    after = hashed.replace('"before"', '"after"')
    got = _place_header(tmp_path / "h", path, hashed, after, _rows(path, hashed))
    assert got == ([(6, 6, "removed"), (6, 6, "added")], [])


def test_a_line_between_two_inline_methods_is_placed_on_their_class(tmp_path: Path) -> None:
    """A member the diff adds between two methods defined in the class body sits below
    one and above the other: the class holds both, so the line is placed on it."""
    path = "src/ui/widget.h"
    inline = WIDGET_H.replace(
        "    int width() const;\n    void resize(int w);\n",
        "    int width() const { return w; }\n    void resize(int v) { w = v; }\n",
    )
    added = inline.replace("{ return w; }\n", "{ return w; }\n    int h = 0;\n")
    unmapped, placed = _place_header(tmp_path, path, inline, added, _rows(path, inline))
    assert (unmapped, placed) == (None, ["ui::Widget"])


def test_placing_many_prototypes_costs_time_linear_in_them() -> None:
    """A diff that changes n prototypes of a class the diff's files define n functions
    of: each prototype finds its function through one index of the names."""
    from tests.unit.code_fixtures import grows_linearly

    def run(n: int) -> None:
        cls = {
            "symbol_id": "c",
            "path": "src/a.h",
            "qualified_name": "A",
            "kind": "class",
            "start_line": 1,
            "end_line": n + 2,
        }
        fns = [
            {
                "symbol_id": f"f{i}",
                "path": "src/a.cpp",
                "qualified_name": f"A::f{i}",
                "signature": "()",
                "kind": "function",
                "start_line": i + 1,
                "end_line": i + 1,
            }
            for i in range(n)
        ]
        body = "".join(f"-    int f{i}();\n+    long f{i}();\n" for i in range(n))
        diff = f"--- a/src/a.h\n+++ b/src/a.h\n@@ -1,{n + 2} +1,{n + 2} @@\n {{\n{body} }};\n"
        _, _, changes = _parse_unified_diff_full(diff)
        placement = place_lines([cls, *fns], changes, new_side={"src/a.h": []})
        assert not placement.unmapped and len(placement.rows) == n + 1

    grows_linearly(run, 2_000, 8_000)


def test_a_python_class_attribute_is_placed_on_the_class(tmp_path: Path) -> None:
    """A Python class body is one scope its indentation keeps: an attribute or docstring
    line outside every method is placed on the class, a module line on nothing, and a
    `def` head whose function pairs with no row, a compound statement's head (the line
    under it is the class's) and a line that opens a string stay changes."""
    path = "src/app/conf.py"
    before = 'class Conf:\n    """Run settings."""\n    retries = 3\n\n    def run(self):\n        return 1\n'
    for sub, (old, new, want) in enumerate(
        (
            ("retries = 3", "retries = 5", (None, ["src.app.conf::Conf"])),
            ("Run settings.", "Settings of a run.", (None, ["src.app.conf::Conf"])),
            (
                "    retries = 3\n",
                "    retries = 3\n    def stop(self): pass\n",
                ([(4, 4, "added")], []),
            ),
            (
                "    retries = 3\n",
                "    retries = 3\n    if DEBUG:\n        retries = 9\n",
                ([(4, 4, "added")], ["src.app.conf::Conf"]),
            ),
            (
                '"""Run settings."""',
                '"""Run settings.',
                ([(2, 2, "added")], ["src.app.conf::Conf"]),
            ),
            # line 2 is blank, where an encoding cookie is read
            ("class Conf:", "LIMIT = 2\n\n\nclass Conf:", ([(1, 1, "added"), (2, 2, "added")], [])),
        )
    ):
        (tmp_path / str(sub)).mkdir()
        after = before.replace(old, new)
        rows = _rows(path, before)
        got = _place_header(tmp_path / str(sub), path, before, after, rows)
        assert got == want, new
    # a closed string holding a `#` or a bracket leaves the line above code that closes
    quoted = before.replace("    retries = 3\n", '    pattern = "#[x("\n    retries = 3\n')
    (tmp_path / "q").mkdir()
    after = quoted.replace("retries = 3", "retries = 5")
    got = _place_header(tmp_path / "q", path, quoted, after, _rows(path, quoted))
    assert got == (None, ["src.app.conf::Conf"])
    # below the last line of a string spread over lines the code above is not known
    spread = before.replace('"""Run settings."""', '"""Run\n    settings."""')
    (tmp_path / "s").mkdir()
    after = spread.replace("retries = 3", "retries = 5")
    got = _place_header(tmp_path / "s", path, spread, after, _rows(path, spread))
    assert got == ([(4, 4, "removed"), (4, 4, "added")], [])
    # a docstring below a generic class head
    generic = before.replace("class Conf:", "class Conf[T](Base):")
    (tmp_path / "g").mkdir()
    after = generic.replace("Run settings.", "Settings of a run.")
    got = _place_header(tmp_path / "g", path, generic, after, _rows(path, generic))
    assert got == (None, ["src.app.conf::Conf"])
    # a line added below a nested class's last line may be the nested class's: no class
    # ends it, so it is placed on neither; one inside the nested class is its own
    nested = "class Outer:\n    class Inner:\n        a = 1\n        z = 0\n\n    c = 3\n"
    rows = _rows(path, nested)
    for sub, (old, new, want) in enumerate(
        (
            ("        z = 0\n", "        z = 0\n        b = 2\n", ([(5, 5, "added")], [])),
            (
                "        a = 1\n",
                "        a = 1\n        b = 2\n",
                (None, ["src.app.conf::Outer::Inner"]),
            ),
        )
    ):
        (tmp_path / f"n{sub}").mkdir()
        got = _place_header(tmp_path / f"n{sub}", path, nested, nested.replace(old, new), rows)
        assert got == want, sub


def test_a_line_in_an_unpaired_function_stays_unmapped(tmp_path: Path) -> None:
    """A line the diff adds inside a function its new side pairs with no row is not
    placed on the class around it."""
    # `resize` is renamed at the head: its body pairs with no row
    path = "src/ui/widget.h"
    inline = WIDGET_H.replace("    void resize(int w);\n", "    void resize(int w) { w_ = w; }\n")
    renamed = inline.replace("resize(int w) { w_ = w; }", "grow(int w) { w_ += w; }")
    (tmp_path / "i").mkdir()
    unmapped, placed = _place_header(tmp_path / "i", path, inline, renamed, _rows(path, inline))
    assert (unmapped, placed) == ([(10, 10, "added")], [])


def test_a_class_seeds_the_walk_only_through_a_line_placed_on_it(tmp_path: Path) -> None:
    """`touched_by_diff`: a member line puts the class among the seeds and the subjects;
    an access specifier, which stays unmapped, leaves it the test gate's alone."""
    from server.code.app.symbol.diff import touched_by_diff

    path = "src/ui/widget.h"
    for case, change, want in (
        ("member", "    int h = 0;\n", (["ui::Widget"], ["ui::Widget"], False)),
        ("access", "protected:\n", ([], ["ui::Widget"], True)),
    ):
        (tmp_path / case).mkdir()
        after = WIDGET_H.replace("    int w = 0;\n", f"    int w = 0;\n{change}")
        *_, diff = _commits(tmp_path / case, path, WIDGET_H, after)
        _, _, changes = _parse_unified_diff_full(diff)
        rows = _rows(path, WIDGET_H)
        seeds, gate, unmapped = touched_by_diff(rows, changes, new_side={path: []})
        names = ([r["qualified_name"] for r in seeds], [r["qualified_name"] for r in gate])
        assert (*names, bool(unmapped)) == want, case
    # the class of one name in two files, whose rows share an id: each is a seed
    other = "src/ui/other.h"
    after = WIDGET_H.replace("    int w = 0;\n", "    int w = 0;\n    int h = 0;\n")
    (tmp_path / "two").mkdir()
    *_, diff = _commits(tmp_path / "two", path, WIDGET_H, after)
    diff += diff.replace(path, other)
    _, _, changes = _parse_unified_diff_full(diff)
    rows = [*_rows(path, WIDGET_H), *_rows(other, WIDGET_H)]
    seeds, _, unmapped = touched_by_diff(rows, changes, new_side={path: [], other: []})
    assert (sorted(r["path"] for r in seeds), bool(unmapped)) == ([other, path], False)


@pytest.mark.parametrize(
    ("text", "types"),
    [
        ("    bool empty(const Rows & rows) const;", ("const Rows&",)),
        ("(const Rows &rows, int n = f(1, 2))", ("const Rows&", "int")),
        ("(void * buf, size_t size, size_t /* alignment */ = 0)", ("void*", "size_t", "size_t")),
        ('(const char * s = "a,b", unsigned int)', ("const char*", "unsigned int")),
        ("(std::map<int, std::string> m = {})", ("std::map<int,std::string>",)),
        ("(void)", ()),
        # an unnamed parameter whose type is qualified: no name to drop
        ("(const Rows, struct Opts)", ("const Rows", "struct Opts")),
        ("    void resize(int w,", None),
    ],
)
def test_parameter_types_drop_names_defaults_and_comments(
    text: str, types: tuple[str, ...] | None
) -> None:
    from server.code.domain.index.cpp_members import parameter_types

    assert parameter_types(text) == types
