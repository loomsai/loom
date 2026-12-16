"""`at_commit` on code.edit_context: `path:line` and `path:symbol` names read at an older
commit are answered at the indexed head, on a real bare mirror of a made-up repository."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any

import pytest

from server.code.api.models_symbol import (
    DIFF_NAMES_LISTED,
    EDIT_CONTEXT_MAX_NAMES,
    CodeEditContextInput,
    CodeEditContextTarget,
    CodeSymbolOutput,
)
from server.code.app import at_commit
from server.code.app.index import mirrors
from server.code.app.symbol import lines_at
from server.code.app.symbol import symbol as handler
from server.core.errors import ValidationError
from server.settings import settings
from tests.unit.code_edit_fakes import EditRepo, edit_row, run_edit_context
from tests.unit.code_fixtures import repo_config


def _git(cwd: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=cwd, check=True, capture_output=True, text=True
    ).stdout.strip()


def _lines(n: int, tag: str) -> str:
    return "".join(f"{tag}{i}\n" for i in range(1, n + 1))


def _repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """An empty repository at `tmp_path/w`, read without the machine's git config."""
    empty = tmp_path / "gitconfig"
    empty.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    wt = tmp_path / "w"
    wt.mkdir()
    _git(wt, "init", "-q", "-b", "main")
    _git(wt, "config", "user.email", "t@example.invalid")
    _git(wt, "config", "user.name", "t")
    return wt


@pytest.fixture
def mirror(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """A commit, then a head that adds two lines at the top of `app/jobs.cc` and rewrites
    its old line 5, renames `lib/old.cc` to `lib/new.cc` with one line added above line 3,
    deletes `gone.cc` and adds `later.cc`; `steady.cc` is the same at both."""
    wt = _repo(tmp_path, monkeypatch)
    (wt / "app").mkdir()
    (wt / "lib").mkdir()
    jobs = _lines(10, "j")
    (wt / "app/jobs.cc").write_text(jobs)
    (wt / "lib/old.cc").write_text(_lines(20, "o"))
    (wt / "gone.cc").write_text("g\n")
    (wt / "steady.cc").write_text("s\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "merge of the reviewed PR")
    old = _git(wt, "rev-parse", "HEAD")
    (wt / "app/jobs.cc").write_text("new1\nnew2\n" + jobs.replace("j5\n", "rewritten\n"))
    _git(wt, "mv", "lib/old.cc", "lib/new.cc")
    (wt / "lib/new.cc").write_text(_lines(20, "o").replace("o3\n", "added\no3\n"))
    _git(wt, "rm", "-q", "gone.cc")
    (wt / "later.cc").write_text("l\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "later work")
    return _serve(tmp_path, wt, old, monkeypatch)


def _serve(tmp_path: Path, wt: Path, old: str, monkeypatch: pytest.MonkeyPatch) -> dict[str, str]:
    """Serve a bare clone of `wt` as the namespace's mirror, with `old` and its head."""
    head = _git(wt, "rev-parse", "HEAD")
    _git(tmp_path, "clone", "-q", "--bare", str(wt), "mirror.git")
    git_dir = str(tmp_path / "mirror.git")
    cfg = repo_config(git_dir=git_dir, git_remote="https://github.com/o/r.git")

    async def served(c: Any, *, op: str = "", head: str = "") -> tuple[str, str]:
        return git_dir, ""

    monkeypatch.setattr(mirrors, "history_dir", served)
    monkeypatch.setattr(at_commit, "repo_for_namespace", lambda org, ns: cfg)
    return {"git_dir": git_dir, "old": old, "head": head}


def _at(mirror: dict[str, str]) -> at_commit.AtCommit:
    return at_commit.AtCommit(sha=mirror["old"], head=mirror["head"], git_dir=mirror["git_dir"])


def test_each_name_is_read_at_the_head(mirror) -> None:
    names = [
        "app/jobs.cc:3",  # moved by the two lines added above it
        "app/jobs.cc:5",  # rewritten since
        "lib/old.cc:10",  # renamed, and one line added above it
        "lib/old.cc:Thing::run",  # renamed
        "gone.cc:1",  # deleted since
        "steady.cc:1",  # the same at both
        "Thing::run",  # a name without a file
    ]
    at_head, differs = asyncio.run(lines_at.names_at_head(_at(mirror), names))
    assert at_head == [
        "app/jobs.cc:5",
        "app/jobs.cc:7",
        "lib/new.cc:11",
        "./lib/new.cc:Thing::run",  # anchored: not placed by its path's suffix
        "",
        "steady.cc:1",
        "Thing::run",
    ]
    assert differs == [
        {"name": "app/jobs.cc:3", "at_head": "app/jobs.cc:5", "line_changed_since_at": False},
        {"name": "app/jobs.cc:5", "at_head": "app/jobs.cc:7", "line_changed_since_at": True},
        {"name": "lib/old.cc:10", "at_head": "lib/new.cc:11", "line_changed_since_at": False},
        {
            "name": "lib/old.cc:Thing::run",
            "at_head": "lib/new.cc:Thing::run",
            "line_changed_since_at": False,
        },
        {"name": "gone.cc:1", "at_head": "", "line_changed_since_at": True},
    ]


def test_at_the_head_the_names_are_unchanged(mirror) -> None:
    at = at_commit.AtCommit(sha=mirror["head"], head=mirror["head"], git_dir="")
    names = ["app/jobs.cc:3"]
    assert asyncio.run(lines_at.names_at_head(at, names)) == (names, [])


@pytest.mark.parametrize(
    "name",
    [
        "later.cc:1",  # added since
        "lib/new.cc:10",  # the renamed file's head path
        "nowhere.cc:1",  # at neither commit
    ],
)
def test_a_file_the_commit_does_not_hold_is_refused(mirror, name) -> None:
    path = name.split(":")[0]
    with pytest.raises(ValidationError, match=f"holds no file at {path} [(]"):
        asyncio.run(lines_at.names_at_head(_at(mirror), [name]))


def test_a_git_read_that_fails_is_a_retry(mirror, monkeypatch) -> None:
    from server.code.app.index import gitrepo
    from server.core.errors import BackendUnavailableError

    async def fails(*_a: Any, **_kw: Any) -> Any:
        raise gitrepo.GitError("timed out")

    monkeypatch.setattr(gitrepo, "file_hunk_headers", fails)
    with pytest.raises(BackendUnavailableError, match="did not diff app/jobs.cc"):
        asyncio.run(lines_at.names_at_head(_at(mirror), ["app/jobs.cc:3"]))
    monkeypatch.setattr(gitrepo, "name_status_renamed", fails)
    with pytest.raises(BackendUnavailableError, match=f"did not diff {mirror['old'][:12]}[.][.]"):
        asyncio.run(lines_at.names_at_head(_at(mirror), ["app/jobs.cc:3"]))
    monkeypatch.setattr(gitrepo, "blob_ids_at", fails)
    with pytest.raises(BackendUnavailableError, match="did not read the files"):
        asyncio.run(lines_at.names_at_head(_at(mirror), ["app/jobs.cc:3"]))


def test_a_name_spelled_with_a_leading_dot_slash_that_did_not_move_is_not_listed(mirror) -> None:
    at_head, differs = asyncio.run(
        lines_at.names_at_head(_at(mirror), ["./steady.cc:1", "./app/jobs.cc:3"])
    )
    assert at_head == ["./steady.cc:1", "app/jobs.cc:5"]
    assert [row["name"] for row in differs] == ["./app/jobs.cc:3"]


def test_a_refused_name_runs_no_diff_of_the_range(mirror, monkeypatch) -> None:
    from server.code.app.index import gitrepo

    async def diffed(*_a: Any, **_kw: Any) -> Any:
        raise AssertionError("the range is diffed only once every file is held")

    monkeypatch.setattr(gitrepo, "name_status_renamed", diffed)
    with pytest.raises(ValidationError, match="holds no file at later.cc"):
        asyncio.run(lines_at.names_at_head(_at(mirror), ["later.cc:1"]))


def test_a_refusal_names_every_absent_file(mirror) -> None:
    names = ["nowhere.cc:1", "later.cc:1", "app/jobs.cc:3"]
    with pytest.raises(ValidationError, match="holds no file at later.cc, nowhere.cc [(]"):
        asyncio.run(lines_at.names_at_head(_at(mirror), names))


def test_a_diff_cut_at_its_bound_is_refused(mirror, monkeypatch) -> None:
    monkeypatch.setattr(lines_at, "_FILE_HUNKS", 1)
    with pytest.raises(ValidationError, match="too large to place"):
        asyncio.run(lines_at.names_at_head(_at(mirror), ["app/jobs.cc:3"]))


class _HeadRepo(EditRepo):
    """`EditRepo` over head rows, at the mirror's head."""

    def __init__(self, rows: list[dict[str, Any]], head: str) -> None:
        super().__init__(rows)
        self.head = head

    async def get_state(self, org: str, ns: str, key: str) -> str:
        return self.head if key == "git_head" else ""


def test_a_batch_reads_the_heads_names_and_answers_under_the_callers(mirror, monkeypatch) -> None:
    asked: list[list[str]] = []

    async def batched(input: CodeEditContextInput, **_kw: Any) -> CodeSymbolOutput:
        asked.append(list(input.names))
        targets = [CodeEditContextTarget(name=n, status="not_found") for n in input.names]
        return CodeSymbolOutput(definitions=[], edit_targets=targets)

    monkeypatch.setattr(handler, "_batched_edit_context", batched)
    monkeypatch.setattr(handler, "CodeRepo", lambda: _HeadRepo([], mirror["head"]))
    names = ["app/jobs.cc:3", "steady.cc:1"]
    query = CodeEditContextInput(org="o", namespace="n", names=names, at_commit=mirror["old"][:12])
    out = asyncio.run(handler._edit_context_at_commit(query))
    assert asked == [["app/jobs.cc:5", "steady.cc:1"]]
    assert [t.name for t in out.edit_targets] == names
    wire = out.model_dump()
    assert wire["at_commit"] == {
        "sha": mirror["old"],
        "head": mirror["head"],
        "names": [
            {"name": "app/jobs.cc:3", "at_head": "app/jobs.cc:5", "line_changed_since_at": False}
        ],
    }
    # without `at_commit` the block is off the wire
    assert "at_commit" not in CodeSymbolOutput(definitions=[]).model_dump()


def test_a_diffs_lines_are_read_at_the_head(mirror, monkeypatch) -> None:
    """A merged pull request's diff, with its merge base as `at_commit`: the old-side names
    are read at the head and answered under the diff's own names."""
    asked: list[list[str]] = []

    async def batched(
        input: CodeEditContextInput, **_kw: Any
    ) -> tuple[CodeSymbolOutput, dict[str, str]]:
        asked.append(list(input.names))
        targets = [CodeEditContextTarget(name=n, status="not_found") for n in input.names]
        return CodeSymbolOutput(definitions=[], edit_targets=targets), {n: n for n in input.names}

    monkeypatch.setattr(handler, "_read_batch", batched)
    monkeypatch.setattr(handler, "CodeRepo", lambda: _HeadRepo([], mirror["head"]))
    diff = (
        "--- a/app/jobs.cc\n+++ b/app/jobs.cc\n@@ -3 +3 @@\n-j3\n+J3\n"
        "--- a/steady.cc\n+++ b/steady.cc\n@@ -1 +1 @@\n-s\n+S\n"
    )
    query = CodeEditContextInput(org="o", namespace="n", diff=diff, at_commit=mirror["old"])
    out = asyncio.run(handler.handle_code_edit_context(query))
    assert asked == [["app/jobs.cc:5", "steady.cc:1"]]
    assert [t.name for t in out.edit_targets] == ["app/jobs.cc:3", "steady.cc:1"]
    assert out.at_commit["names"] == [
        {"name": "app/jobs.cc:3", "at_head": "app/jobs.cc:5", "line_changed_since_at": False}
    ]


def test_a_diffs_unread_definition_is_listed_once_under_the_diffs_own_name(
    mirror, monkeypatch
) -> None:
    """Past a bound of eight, two old-side runs that reach one head definition list it
    once, by the first run as the diff spells it; the `at_commit` block names only the
    runs the answer reads or lists."""
    monkeypatch.setattr(settings, "code_edit_context_diff_reads", 8)
    # lib/old.cc's line n is the head's lib/new.cc line n + 1 from line 3 on
    rows = [
        edit_row(f"f{n}", f"lib::f{n}", "lib/new.cc", start_line=n + 1, end_line=n + 1)
        for n in range(3, 11)
    ]
    rows.append(edit_row("f12", "lib::f12", "lib/new.cc", start_line=13, end_line=16))
    hunks = "".join(f"@@ -{n} +{n} @@\n-o{n}\n+x\n" for n in [*range(3, 11), 12, 14])
    diff = f"--- a/lib/old.cc\n+++ b/lib/new.cc\n{hunks}"
    out = run_edit_context(
        _HeadRepo(rows, mirror["head"]), org="o", namespace="n", diff=diff, at_commit=mirror["old"]
    )
    read = [f"lib/old.cc:{n}" for n in range(3, 11)]
    assert [t.name for t in out.edit_targets] == read
    assert all(t.status == "resolved" for t in out.edit_targets)
    assert out.names_not_read == ["lib/old.cc:12"]
    assert [row["name"] for row in out.at_commit["names"]] == [*read, "lib/old.cc:12"]
    assert out.at_commit["names"][-1]["last"] == "lib/old.cc:14"


def test_a_diffs_runs_past_its_token_budget_are_listed_under_the_diffs_own_names(
    mirror, monkeypatch
) -> None:
    """Under `at_commit`, the read past `token_budget` and the run in no definition after
    it are listed by their old-side names, not counted, and the cut read's first run keeps
    its `at_commit` row with the last of its runs."""
    from server.code.domain.units import estimate_unit_tokens

    monkeypatch.setattr(settings, "code_edit_context_diff_reads", 8)
    # lib/old.cc's line n is the head's lib/new.cc line n + 1 from line 3 on
    rows = [
        edit_row("f3", "lib::f3", "lib/new.cc", start_line=4, end_line=4),
        edit_row("f4", "lib::f4", "lib/new.cc", start_line=5, end_line=5),
        edit_row("f12", "lib::f12", "lib/new.cc", start_line=13, end_line=16),
    ]
    hunks = "".join(f"@@ -{n} +{n} @@\n-o{n}\n+x\n" for n in (3, 4, 12, 14, 18))
    diff = f"--- a/lib/old.cc\n+++ b/lib/new.cc\n{hunks}"
    asked = {"org": "o", "namespace": "n", "diff": diff, "at_commit": mirror["old"]}
    whole = run_edit_context(_HeadRepo(rows, mirror["head"]), **asked)
    sizes = {d.unit_id: estimate_unit_tokens(d) for d in whole.definitions}
    budget = sizes["f3"] + sizes["f4"] + sizes["f12"] // 2
    out = run_edit_context(_HeadRepo(rows, mirror["head"]), token_budget=budget, **asked)
    assert [t.name for t in out.edit_targets] == ["lib/old.cc:3", "lib/old.cc:4"]
    assert out.names_not_read == ["lib/old.cc:12", "lib/old.cc:18"]
    assert out.names_not_listed == 0
    rows_by_name = {row["name"]: row for row in out.at_commit["names"]}
    assert rows_by_name["lib/old.cc:12"]["last"] == "lib/old.cc:14"


def test_a_diff_diffs_only_the_files_it_takes(tmp_path, monkeypatch) -> None:
    """Under `at_commit`, a bound of eight takes the first eight of twelve files: eight git
    diffs, and each file's run above its definition is answered `not_found` with the
    candidates of its head rows."""
    from server.code.app.index import gitrepo

    monkeypatch.setattr(settings, "code_edit_context_diff_reads", 8)
    wt = _repo(tmp_path, monkeypatch)
    for n in range(12):
        (wt / f"m{n}.cc").write_text(_lines(20, "x"))
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "merge of the reviewed PR")
    old = _git(wt, "rev-parse", "HEAD")
    for n in range(12):  # one line added at the top of every file
        (wt / f"m{n}.cc").write_text("top\n" + _lines(20, "x"))
    _git(wt, "commit", "-q", "-am", "later work")
    mirror = _serve(tmp_path, wt, old, monkeypatch)
    diffed: list[str] = []
    file_hunk_headers = gitrepo.file_hunk_headers

    async def counted(git_dir: str, base: str, path: str, *args: Any, **kw: Any) -> Any:
        diffed.append(path)
        return await file_hunk_headers(git_dir, base, path, *args, **kw)

    monkeypatch.setattr(gitrepo, "file_hunk_headers", counted)
    # old line n is head line n + 1: f<n> spans old lines 10 to 15
    rows = [
        edit_row(f"f{n}", f"m{n}::f{n}", f"m{n}.cc", start_line=11, end_line=16) for n in range(12)
    ]
    hunks = "@@ -2 +2 @@\n-x2\n+y\n@@ -12 +12 @@\n-x12\n+y\n"
    diff = "".join(f"--- a/m{n}.cc\n+++ b/m{n}.cc\n{hunks}" for n in range(12))
    out = run_edit_context(
        _HeadRepo(rows, mirror["head"]), org="o", namespace="n", diff=diff, at_commit=old
    )
    assert sorted(diffed) == sorted(f"m{n}.cc" for n in range(8))
    by_name = {t.name: t for t in out.edit_targets}
    assert [by_name[f"m{n}.cc:12"].status for n in range(8)] == ["resolved"] * 8
    for n in range(8):
        outside = by_name[f"m{n}.cc:2"]
        assert outside.status == "not_found"
        assert [c["qualified_name"] for c in outside.candidates] == [f"m{n}::f{n}"]
    assert out.names_not_read == [f"m{n}.cc:{line}" for n in range(8, 12) for line in (2, 12)]


def test_thousands_of_moved_runs_answer_each_definition_and_gone_file_once(
    tmp_path, monkeypatch
) -> None:
    """2,000 runs in three definitions the head moved down a line, and 1,000 runs of a
    file the head deleted: each definition and the deleted file are answered once, by
    their first run, and only those runs keep an `at_commit` entry."""
    wt = _repo(tmp_path, monkeypatch)
    (wt / "big.cc").write_text(_lines(6000, "x"))
    (wt / "gone.cc").write_text(_lines(3000, "g"))
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "merge of the reviewed PR")
    old = _git(wt, "rev-parse", "HEAD")
    (wt / "big.cc").write_text("top\n" + _lines(6000, "x"))
    _git(wt, "rm", "-q", "gone.cc")
    _git(wt, "commit", "-q", "-am", "later work")
    mirror = _serve(tmp_path, wt, old, monkeypatch)
    # old lines 2000n + 1 to 2000n + 2000 are f<n>, one line lower at the head
    rows = [
        edit_row(f"f{n}", f"big::f{n}", "big.cc", start_line=2000 * n + 2, end_line=2000 * n + 2001)
        for n in range(3)
    ]
    big, gone = list(range(1, 6000, 3)), list(range(1, 3000, 3))
    diff = "".join(
        f"--- a/{path}\n+++ b/{path}\n" + "".join(f"@@ -{n} +{n} @@\n-a\n+b\n" for n in lines)
        for path, lines in (("big.cc", big), ("gone.cc", gone))
    )
    out = run_edit_context(
        _HeadRepo(rows, mirror["head"]), org="o", namespace="n", diff=diff, at_commit=old
    )
    firsts = [f"big.cc:{next(line for line in big if line > 2000 * n)}" for n in range(3)]
    assert [(t.name, t.status) for t in out.edit_targets] == [
        *[(name, "resolved") for name in firsts],
        ("gone.cc:1", "not_found"),
    ]
    assert [row["name"] for row in out.at_commit["names"]] == [*firsts, "gone.cc:1"]
    lasts = [f"big.cc:{max(line for line in big if line <= 2000 * (n + 1))}" for n in range(3)]
    assert [row["last"] for row in out.at_commit["names"]] == [*lasts, "gone.cc:2998"]
    assert not out.names_not_read and not out.names_not_listed
    assert len(out.model_dump_json()) < 5_000


def test_runs_are_grouped_by_the_read_that_answers_them() -> None:
    """Runs whose head names share one read, and runs of a gone file, map to the first
    run of their read; each first run maps to the last run of it."""
    names = ["a.cc:1", "a.cc:4", "gone.cc:2", "a.cc:9", "gone.cc:7", "b.cc:3"]
    at_head = ["a.cc:1", "a.cc:5", "", "a.cc:10", "", "b.cc:3"]
    first_run, last_run = handler._runs_by_read(
        names,
        at_head,
        {"a.cc:1": "a.cc:1", "a.cc:5": "a.cc:5", "a.cc:10": "a.cc:1", "b.cc:3": "b.cc:3"},
    )
    assert first_run == {
        "a.cc:1": "a.cc:1",
        "a.cc:5": "a.cc:4",
        "gone.cc": "gone.cc:2",
        "b.cc:3": "b.cc:3",
    }
    assert last_run == {
        "a.cc:1": "a.cc:9",
        "a.cc:4": "a.cc:4",
        "gone.cc:2": "gone.cc:7",
        "b.cc:3": "b.cc:3",
    }


def test_a_run_that_stands_for_later_runs_names_the_last_of_them(tmp_path, monkeypatch) -> None:
    """The head holds `same.cc` as the commit does. Runs at lines 3 and 9 of `f` and 5 of
    `h`, nested in it, are answered by 3 and 5; 3's entry, added though the head did not
    move it, gives 9 as `last`, and 5, which stands for no later run, has no entry."""
    wt = _repo(tmp_path, monkeypatch)
    (wt / "same.cc").write_text(_lines(20, "s"))
    (wt / "other.cc").write_text("o\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "merge of the reviewed PR")
    old = _git(wt, "rev-parse", "HEAD")
    (wt / "other.cc").write_text("p\n")
    _git(wt, "commit", "-q", "-am", "later work")
    mirror = _serve(tmp_path, wt, old, monkeypatch)
    rows = [
        edit_row("f", "same::f", "same.cc", start_line=2, end_line=10),
        edit_row("h", "same::h", "same.cc", start_line=5, end_line=6),
    ]
    hunks = "".join(f"@@ -{n} +{n} @@\n-s{n}\n+t\n" for n in (3, 5, 9))
    out = run_edit_context(
        _HeadRepo(rows, mirror["head"]),
        org="o",
        namespace="n",
        diff=f"--- a/same.cc\n+++ b/same.cc\n{hunks}",
        at_commit=old,
    )
    assert [(t.name, t.status) for t in out.edit_targets] == [
        ("same.cc:3", "resolved"),
        ("same.cc:5", "resolved"),
    ]
    assert out.at_commit["names"] == [
        {
            "name": "same.cc:3",
            "at_head": "same.cc:3",
            "line_changed_since_at": False,
            "last": "same.cc:9",
        }
    ]


def test_runs_the_head_moved_onto_one_line_are_read_and_priced_once(tmp_path, monkeypatch) -> None:
    """The head removed old lines 100 to 3000: the diff's ~1,000 runs there all land on
    head line 99, are read once and cost the tokens of one run."""
    wt = _repo(tmp_path, monkeypatch)
    (wt / "big.cc").write_text(_lines(3000, "x"))
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "merge of the reviewed PR")
    old = _git(wt, "rev-parse", "HEAD")
    (wt / "big.cc").write_text(_lines(99, "x"))
    _git(wt, "commit", "-q", "-am", "later work")
    mirror = _serve(tmp_path, wt, old, monkeypatch)
    rows = [edit_row("f", "big::f", "big.cc", start_line=1, end_line=99)]

    def answer(lines: list[int]) -> CodeSymbolOutput:
        hunks = "".join(f"@@ -{n} +{n} @@\n-a\n+b\n" for n in lines)
        return run_edit_context(
            _HeadRepo(rows, mirror["head"]),
            org="o",
            namespace="n",
            diff=f"--- a/big.cc\n+++ b/big.cc\n{hunks}",
            at_commit=old,
        )

    many, one = answer(list(range(100, 3000, 3))), answer([100])
    assert [(t.name, t.status) for t in many.edit_targets] == [("big.cc:100", "resolved")]
    assert many.tokens_returned == one.tokens_returned


def test_runs_in_no_definition_past_the_bound_count_each_run(tmp_path, monkeypatch) -> None:
    """Past a bound of eight runs in no definition, `names_not_listed` counts the diff's
    runs, not the head lines: the ~970 runs the head moved onto line 99 count each."""
    monkeypatch.setattr(settings, "code_edit_context_diff_reads", 8)
    wt = _repo(tmp_path, monkeypatch)
    (wt / "big.cc").write_text(_lines(3000, "x"))
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "merge of the reviewed PR")
    old = _git(wt, "rev-parse", "HEAD")
    (wt / "big.cc").write_text(_lines(99, "x"))
    _git(wt, "commit", "-q", "-am", "later work")
    mirror = _serve(tmp_path, wt, old, monkeypatch)
    repo = _HeadRepo([edit_row("f", "big::f", "big.cc", start_line=1, end_line=5)], mirror["head"])
    moved = list(range(100, 3000, 3))  # all on head line 99
    hunks = "".join(f"@@ -{n} +{n} @@\n-a\n+b\n" for n in [*range(10, 18), 20, *moved])
    out = run_edit_context(
        repo,
        org="o",
        namespace="n",
        diff=f"--- a/big.cc\n+++ b/big.cc\n{hunks}",
        at_commit=old,
    )
    assert [t.name for t in out.edit_targets] == [f"big.cc:{n}" for n in range(10, 18)]
    assert not out.names_not_read
    assert out.names_not_listed == 1 + len(moved)
    (trace,) = [t for t in repo.traces if t["route"] == "edit_context_diff_batch"]
    assert trace["args"]["unread_n"] == 1 + len(moved)


def test_runs_past_the_listed_bound_keep_no_at_commit_entry(tmp_path, monkeypatch) -> None:
    """Past a bound of eight and the 256 names a response lists, the definitions only
    counted in `names_not_listed` keep no `at_commit` entry."""
    monkeypatch.setattr(settings, "code_edit_context_diff_reads", 8)
    count = 8 + DIFF_NAMES_LISTED + 5
    wt = _repo(tmp_path, monkeypatch)
    (wt / "big.cc").write_text(_lines(count, "x"))
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "merge of the reviewed PR")
    old = _git(wt, "rev-parse", "HEAD")
    (wt / "big.cc").write_text("top\n" + _lines(count, "x"))
    _git(wt, "commit", "-q", "-am", "later work")
    mirror = _serve(tmp_path, wt, old, monkeypatch)
    # old line n is f<n>, one line lower at the head
    rows = [
        edit_row(f"f{n}", f"big::f{n}", "big.cc", start_line=n + 1, end_line=n + 1)
        for n in range(1, count + 1)
    ]
    hunks = "".join(f"@@ -{n} +{n} @@\n-a\n+b\n" for n in range(1, count + 1))
    out = run_edit_context(
        _HeadRepo(rows, mirror["head"]),
        org="o",
        namespace="n",
        diff=f"--- a/big.cc\n+++ b/big.cc\n{hunks}",
        at_commit=old,
    )
    shown = [f"big.cc:{n}" for n in range(1, 8 + DIFF_NAMES_LISTED + 1)]
    assert [t.name for t in out.edit_targets] + out.names_not_read == shown
    assert out.names_not_listed == 5
    assert [row["name"] for row in out.at_commit["names"]] == shown


def test_two_names_that_read_as_one_head_name_are_each_answered(mirror, monkeypatch) -> None:
    """Targets are paired with the caller's names by the head name each reads as, so two
    spellings of one line both get the definition."""
    rows = [edit_row("run", "app::run", "app/jobs.cc", start_line=4, end_line=8)]
    names = ["app/jobs.cc:3", "./app/jobs.cc:3"]
    out = run_edit_context(
        _HeadRepo(rows, mirror["head"]),
        org="o",
        namespace="n",
        names=names,
        at_commit=mirror["old"],
    )
    assert [(t.name, t.status) for t in out.edit_targets] == [
        ("app/jobs.cc:3", "resolved"),
        ("./app/jobs.cc:3", "resolved"),
    ]
    assert [d.unit_id for d in out.definitions] == ["run"]


def test_a_names_batch_lists_what_its_token_budget_cut_under_the_callers_names(
    mirror,
) -> None:
    from server.code.domain.units import estimate_unit_tokens

    rows = [
        edit_row("f3", "lib::f3", "lib/new.cc", start_line=4, end_line=4),
        edit_row("f12", "lib::f12", "lib/new.cc", start_line=13, end_line=16),
    ]
    names = ["lib/old.cc:3", "lib/old.cc:12", "lib/old.cc:14"]
    asked = {"org": "o", "namespace": "n", "names": names, "at_commit": mirror["old"]}
    whole = run_edit_context(_HeadRepo(rows, mirror["head"]), **asked)
    sizes = {d.unit_id: estimate_unit_tokens(d) for d in whole.definitions}
    budget = sizes["f3"] + sizes["f12"] // 2
    out = run_edit_context(_HeadRepo(rows, mirror["head"]), token_budget=budget, **asked)
    assert [(t.name, t.status) for t in out.edit_targets] == [("lib/old.cc:3", "resolved")]
    assert out.names_not_read == names[1:]


def test_one_name_is_read_at_the_head(mirror, monkeypatch) -> None:
    asked: list[str] = []

    async def single(input: CodeEditContextInput) -> CodeSymbolOutput:
        asked.append(input.name)
        return CodeSymbolOutput(definitions=[])

    monkeypatch.setattr(handler, "_single_edit_context", single)
    monkeypatch.setattr(handler, "CodeRepo", lambda: _HeadRepo([], mirror["head"]))
    query = CodeEditContextInput(
        org="o", namespace="n", name="lib/old.cc:10", at_commit=mirror["old"]
    )
    out = asyncio.run(handler._edit_context_at_commit(query))
    assert asked == ["lib/new.cc:11"]
    assert out.at_commit["names"] == [
        {"name": "lib/old.cc:10", "at_head": "lib/new.cc:11", "line_changed_since_at": False}
    ]


def test_a_line_is_placed_by_the_hunks_above_and_around_it() -> None:
    from server.code.domain.lines_since import Hunk, HunkIndex, Placed, hunks

    def placed(hunks_of_file: list[Hunk], line: int) -> Placed:
        return HunkIndex(hunks_of_file).placed(line)

    diff = "@@ -2,0 +3,2 @@\n+a\n+b\n@@ -5 +7 @@\n-x\n+y\n@@ -8,2 +9,0 @@\n-p\n-q\n"
    assert hunks(diff) == [Hunk(2, 0, 3, 2), Hunk(5, 1, 7, 1), Hunk(8, 2, 9, 0)]
    hunks_of_file = hunks(diff)
    assert placed(hunks_of_file, 1) == Placed(1, False)  # above every hunk
    assert placed(hunks_of_file, 3) == Placed(5, False)  # below the two lines added
    assert placed(hunks_of_file, 5) == Placed(7, True)  # rewritten
    assert placed(hunks_of_file, 9) == Placed(9, True)  # removed: the line kept before the cut
    assert placed(hunks_of_file, 12) == Placed(12, False)  # +2 and -2 above it
    # a hunk that shrinks: a line past its new side lands on the new side's last line
    assert placed(hunks("@@ -4,3 +4 @@\n"), 6) == Placed(4, True)
    # a removal at the top lands on line 1, one at the end on the last line kept
    assert placed(hunks("@@ -1,2 +0,0 @@\n"), 1) == Placed(1, True)
    assert placed(hunks("@@ -9,2 +8,0 @@\n"), 10) == Placed(8, True)


def test_every_line_no_hunk_touches_lands_on_its_own_text(tmp_path) -> None:
    """Random edits of a file, each diffed by git: a line placed unchanged holds the same
    text in the later file, and a line placed as changed is a line the later file has."""
    import random

    from server.code.domain.lines_since import HunkIndex, hunks

    rng = random.Random(7)
    for case in range(200):
        before = [f"l{i}" for i in range(rng.randint(0, 30))]
        after = list(before)
        for _ in range(rng.randint(0, 5)):
            at = rng.randint(0, len(after))
            roll = rng.random()
            if roll < 0.4:
                after[at:at] = [f"n{case}.{rng.random()}" for _ in range(rng.randint(1, 3))]
            elif roll < 0.7:
                del after[at : at + rng.randint(1, 3)]
            elif after:
                after[at : at + 1] = [f"r{rng.random()}"]
        (tmp_path / "a").write_text("".join(f"{x}\n" for x in before))
        (tmp_path / "b").write_text("".join(f"{x}\n" for x in after))
        diff = subprocess.run(
            ["git", "diff", "--no-index", "--no-color", "--no-ext-diff", "-U0", "a", "b"],
            cwd=tmp_path,
            capture_output=True,
            text=True,
        ).stdout
        index = HunkIndex(hunks(diff))
        for line, text in enumerate(before, 1):
            to, changed = index.placed(line)
            if not changed:
                assert after[to - 1] == text, (case, line)
            elif after:
                assert 1 <= to <= len(after), (case, line)


def test_the_op_refuses_at_commit_with_clues_and_passes_none_to_its_symbol_read(
    monkeypatch,
) -> None:
    from server.code.app.symbol.edit_target import EditTarget

    monkeypatch.setattr(handler, "require_code_intel", lambda: None)
    with pytest.raises(ValidationError, match="clues are text of the indexed head"):
        asyncio.run(
            handler.handle_code_edit_context(
                CodeEditContextInput(
                    org="o", namespace="n", name="app/jobs.cc", clues=["x()"], at_commit="abcd"
                )
            )
        )
    seen: list[Any] = []

    async def symbol(query: Any, **_kw: Any) -> CodeSymbolOutput:
        seen.append(query)
        return CodeSymbolOutput(definitions=[])

    monkeypatch.setattr(handler, "handle_code_symbol", symbol)
    query = CodeEditContextInput(org="o", namespace="n", name="app/jobs.cc:3", at_commit="abcd")
    asyncio.run(handler._edit_context_for_target(query, EditTarget(name="app/jobs.cc:5")))
    assert seen[0].at_commit == "" and seen[0].name == "app/jobs.cc:5"


def test_the_op_reads_names_at_the_commit(mirror, monkeypatch) -> None:
    asked: list[list[str]] = []

    async def batched(input: CodeEditContextInput, **_kw: Any) -> CodeSymbolOutput:
        asked.append(list(input.names))
        targets = [CodeEditContextTarget(name=n, status="not_found") for n in input.names]
        return CodeSymbolOutput(definitions=[], edit_targets=targets)

    monkeypatch.setattr(handler, "require_code_intel", lambda: None)
    monkeypatch.setattr(handler, "_batched_edit_context", batched)
    monkeypatch.setattr(handler, "CodeRepo", lambda: _HeadRepo([], mirror["head"]))
    query = CodeEditContextInput(
        org="o", namespace="n", names=["app/jobs.cc:3"], at_commit=mirror["old"]
    )
    out = asyncio.run(handler.handle_code_edit_context(query))
    assert asked == [["app/jobs.cc:5"]] and out.edit_targets[0].name == "app/jobs.cc:3"


def test_a_deleted_files_names_resolve_nothing(mirror, monkeypatch) -> None:
    """A name of a file the head no longer holds is answered not found without a lookup,
    which could place a `path:symbol` on another file by its path's suffix."""
    asked: list[list[str]] = []

    async def batched(input: CodeEditContextInput, **_kw: Any) -> CodeSymbolOutput:
        asked.append(list(input.names))
        targets = [CodeEditContextTarget(name=n, status="resolved") for n in input.names]
        return CodeSymbolOutput(definitions=[], edit_targets=targets)

    async def single(input: CodeEditContextInput) -> CodeSymbolOutput:
        raise AssertionError("a deleted file's name is not looked up")

    monkeypatch.setattr(handler, "_batched_edit_context", batched)
    monkeypatch.setattr(handler, "_single_edit_context", single)
    monkeypatch.setattr(handler, "CodeRepo", lambda: _HeadRepo([], mirror["head"]))
    names = ["gone.cc:f", "steady.cc:1", "gone.cc:1"]
    query = CodeEditContextInput(org="o", namespace="n", names=names, at_commit=mirror["old"])
    out = asyncio.run(handler._edit_context_at_commit(query))
    assert asked == [["steady.cc:1"]]
    assert [(t.name, t.status) for t in out.edit_targets] == [
        ("gone.cc:f", "not_found"),
        ("steady.cc:1", "resolved"),
        ("gone.cc:1", "not_found"),
    ]
    # a symbol has no line the head rewrote: only the line's name carries the flag
    assert [(r["name"], r["line_changed_since_at"]) for r in out.at_commit["names"]] == [
        ("gone.cc:f", False),
        ("gone.cc:1", True),
    ]
    one = query.model_copy(update={"names": [], "name": "gone.cc:f"})
    out = asyncio.run(handler._edit_context_at_commit(one))
    assert out.definitions == [] and out.at_commit["names"][0]["at_head"] == ""


def test_only_the_hunk_headers_of_a_long_changed_line_are_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A changed line longer than one read of git's output, and one that starts with `@@`,
    leave the headers whole and add none."""
    from server.code.app.index import gitrepo

    wt = _repo(tmp_path, monkeypatch)
    long = "x" * 300_000
    (wt / "f.txt").write_text(f"a\n{long}\nb\nc\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "one")
    old = _git(wt, "rev-parse", "HEAD")
    (wt / "f.txt").write_text(f"a\n{long}y\nb\n@@ -9 +9 @@\n")
    _git(wt, "commit", "-qam", "two")
    head = _git(wt, "rev-parse", "HEAD")
    git_dir = str(wt / ".git")
    headers, cut = asyncio.run(
        gitrepo.file_hunk_headers(git_dir, old, "f.txt", head, "f.txt", max_headers=10)
    )
    assert (headers, cut) == (["@@ -2 +2 @@", "@@ -4 +4 @@"], False)
    assert asyncio.run(
        gitrepo.file_hunk_headers(git_dir, old, "f.txt", head, "f.txt", max_headers=1)
    ) == (["@@ -2 +2 @@"], True)


def test_a_hunk_header_split_across_reads_is_read_whole() -> None:
    from server.code.app.index.gitrepo import hunk_header_lines

    pieces = [
        b"diff --git a/f b/f\n@",
        b"@ -3 +3,2 @@ int f()\n-x\n+y\n+z\n@@ -9,0 +1",
        b"1 @@\n+@@ -1 +1 @@\n",
    ]
    found, open_line = [], b""
    for piece in pieces:
        headers, open_line = hunk_header_lines(open_line, piece)
        found += headers
    assert (found, open_line) == (["@@ -3 +3,2 @@", "@@ -9,0 +11 @@"], b"")


def test_a_file_git_would_call_binary_still_places_its_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A NUL byte in a file, or a `-diff` attribute on it, would make git print `Binary
    files differ` and no hunks."""
    from server.code.app.index import gitrepo
    from server.code.domain.lines_since import HunkIndex, Placed, hunks

    wt = _repo(tmp_path, monkeypatch)
    (wt / ".gitattributes").write_text("gen.txt -diff\n")
    (wt / "nul.bin").write_bytes(b"a\x00\nb\nc\n")
    (wt / "gen.txt").write_text("a\nb\nc\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "one")
    old = _git(wt, "rev-parse", "HEAD")
    (wt / "nul.bin").write_bytes(b"new\na\x00\nb\nc\n")
    (wt / "gen.txt").write_text("new\na\nb\nc\n")
    _git(wt, "commit", "-qam", "two")
    head = _git(wt, "rev-parse", "HEAD")
    git_dir = str(wt / ".git")
    for path in ("nul.bin", "gen.txt"):
        headers, _ = asyncio.run(
            gitrepo.file_hunk_headers(git_dir, old, path, head, path, max_headers=10)
        )
        assert HunkIndex(hunks("\n".join(headers))).placed(3) == Placed(4, False)


def test_a_failed_file_diff_stops_the_others_and_a_refusal_wins(mirror, monkeypatch) -> None:
    from server.code.app.index import gitrepo
    from server.core.errors import BackendUnavailableError

    stopped = []

    async def diffed(git_dir, base, path, head, head_path, **_kw):
        if path == "app/jobs.cc":
            raise gitrepo.GitError("bad object")
        try:
            await asyncio.sleep(30)
        finally:
            stopped.append(path)
        return [], False

    monkeypatch.setattr(gitrepo, "file_hunk_headers", diffed)
    names = ["app/jobs.cc:3", "lib/old.cc:10"]
    with pytest.raises(BackendUnavailableError) as raised:
        asyncio.run(lines_at.names_at_head(_at(mirror), names))
    assert stopped == ["lib/old.cc"]
    assert isinstance(raised.value.__cause__, gitrepo.GitError)

    async def cut_or_failed(git_dir, base, path, head, head_path, **_kw):
        if path == "app/jobs.cc":
            raise gitrepo.GitError("bad object")
        return [], True

    monkeypatch.setattr(gitrepo, "file_hunk_headers", cut_or_failed)
    with pytest.raises(ValidationError, match="too large to place"):
        asyncio.run(lines_at.names_at_head(_at(mirror), names))


def test_a_file_that_became_a_symlink_reads_as_gone_and_symbols_are_anchored(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A type change leaves no regular file at the path to diff; an unchanged file's
    `path:symbol` is looked up at its path too."""
    wt = _repo(tmp_path, monkeypatch)
    (wt / "kept.cc").write_text("k\n")
    (wt / "real.cc").write_text("r\n")
    (wt / "link.cc").write_text("l\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "one")
    old = _git(wt, "rev-parse", "HEAD")
    (wt / "link.cc").unlink()
    (wt / "link.cc").symlink_to("real.cc")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "two")
    at = at_commit.AtCommit(sha=old, head=_git(wt, "rev-parse", "HEAD"), git_dir=str(wt / ".git"))
    out, differs = asyncio.run(lines_at.names_at_head(at, ["link.cc:1", "kept.cc:k"]))
    assert out == ["", "./kept.cc:k"]
    assert differs == [{"name": "link.cc:1", "at_head": "", "line_changed_since_at": True}]


def _gitlink(wt: Path, path: str) -> None:
    """Stage `path` as a submodule (a gitlink to the repository's own HEAD)."""
    head = _git(wt, "rev-parse", "HEAD")
    _git(wt, "update-index", "--add", "--cacheinfo", f"160000,{head},{path}")


def test_a_path_that_is_a_submodule_is_refused_at_the_commit_and_gone_at_the_head(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wt = _repo(tmp_path, monkeypatch)
    (wt / "a.cc").write_text("a\n")
    (wt / "b.cc").write_text("b\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "one")
    _gitlink(wt, "vendor/lib.cc")
    _git(wt, "commit", "-q", "-m", "a submodule")
    old = _git(wt, "rev-parse", "HEAD")
    _git(wt, "rm", "-q", "--cached", "b.cc")
    (wt / "b.cc").unlink()
    _gitlink(wt, "b.cc")
    _git(wt, "commit", "-q", "-m", "b.cc is a submodule now")
    at = at_commit.AtCommit(sha=old, head=_git(wt, "rev-parse", "HEAD"), git_dir=str(wt / ".git"))
    with pytest.raises(ValidationError, match="holds no file at vendor/lib.cc [(]none there, a"):
        asyncio.run(lines_at.names_at_head(at, ["vendor/lib.cc:1"]))
    out, differs = asyncio.run(lines_at.names_at_head(at, ["b.cc:1", "a.cc:1"]))
    assert out == ["", "a.cc:1"]
    assert differs == [{"name": "b.cc:1", "at_head": "", "line_changed_since_at": True}]


def test_a_line_rewritten_where_it_stands_is_listed_by_its_flag(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    wt = _repo(tmp_path, monkeypatch)
    (wt / "a.cc").write_text("x\ny\nz\n")
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "one")
    old = _git(wt, "rev-parse", "HEAD")
    (wt / "a.cc").write_text("x\nY\nz\n")
    _git(wt, "commit", "-qam", "two")
    at = at_commit.AtCommit(sha=old, head=_git(wt, "rev-parse", "HEAD"), git_dir=str(wt / ".git"))
    out, differs = asyncio.run(lines_at.names_at_head(at, ["a.cc:2", "a.cc:3"]))
    assert out == ["a.cc:2", "a.cc:3"]
    assert differs == [{"name": "a.cc:2", "at_head": "a.cc:2", "line_changed_since_at": True}]


def test_at_most_eight_files_are_diffed_at_once(tmp_path, monkeypatch) -> None:
    """Each named file changed since `at_commit` takes one git diff, eight at a time."""
    wt = _repo(tmp_path, monkeypatch)
    for n in range(12):
        (wt / f"f{n}.cc").write_text(_lines(5, "a"))
    _git(wt, "add", ".")
    _git(wt, "commit", "-q", "-m", "base")
    old = _git(wt, "rev-parse", "HEAD")
    for n in range(12):
        (wt / f"f{n}.cc").write_text("top\n" + _lines(5, "a"))
    _git(wt, "commit", "-q", "-am", "later")
    head = _git(wt, "rev-parse", "HEAD")
    reading = peak = 0
    headers = lines_at.gitrepo.file_hunk_headers

    async def counted(*args: Any, **kwargs: Any) -> Any:
        nonlocal reading, peak
        reading += 1
        peak = max(peak, reading)
        try:
            await asyncio.sleep(0.01)
            return await headers(*args, **kwargs)
        finally:
            reading -= 1

    monkeypatch.setattr(lines_at.gitrepo, "file_hunk_headers", counted)
    at = at_commit.AtCommit(sha=old, head=head, git_dir=str(wt / ".git"))
    names = [f"f{n}.cc:3" for n in range(12)]
    at_head, _ = asyncio.run(lines_at.names_at_head(at, names))
    assert at_head == [f"f{n}.cc:4" for n in range(12)] and peak == 8

    # a failed diff cancels the running ones and the ones still waiting for the gate
    from server.core.errors import BackendUnavailableError

    started: list[str] = []

    async def first_fails(git_dir: str, sha: str, path: str, *args: Any, **kwargs: Any) -> Any:
        nonlocal reading
        started.append(path)
        reading += 1
        try:
            if path == "f0.cc":
                raise lines_at.gitrepo.GitError("timed out")
            await asyncio.sleep(1)
            return await headers(git_dir, sha, path, *args, **kwargs)
        finally:
            reading -= 1

    monkeypatch.setattr(lines_at.gitrepo, "file_hunk_headers", first_fails)

    async def fails() -> int:
        with pytest.raises(BackendUnavailableError, match="did not diff f0.cc"):
            await lines_at.names_at_head(at, names)
        await asyncio.sleep(0)
        return reading  # before the loop's shutdown cancels anything left running

    assert asyncio.run(fails()) == 0
    # the slot f0 frees may start one more before the cancel lands; the rest never start
    assert len(started) <= EDIT_CONTEXT_MAX_NAMES + 1
