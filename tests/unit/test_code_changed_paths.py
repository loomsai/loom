"""code.changed_paths (`server/code/app/changed_paths.py`): the paths that differ between
a commit a checkout holds and the namespace's indexed commit, read from a mirror. An
answer is the complete list (`known`) or no list at all, whatever the mirror holds."""

from __future__ import annotations

import asyncio
import subprocess
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from server.code.api.models_hooks import CodeChangedPathsInput, CodeChangedPathsOutput
from server.code.app import changed_paths as cp
from server.code.app import commit_cache
from server.code.app.index import gitrepo
from server.core import ttl_cache
from server.observability import degradations
from tests.unit.clock_fake import ManualClock

ORG, NS = "acme", "code-app"
UNKNOWN = "f" * 40  # a commit no mirror here holds
ENTRY = object()  # the namespace's repository entry, as `repo_for_namespace` returns it


def _git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
        cwd=cwd,
        check=True,
        capture_output=True,
        text=True,
    )
    return done.stdout.strip()


@pytest.fixture(scope="module")
def mirror(tmp_path_factory: pytest.TempPathFactory) -> tuple[str, str, str]:
    """(git_dir, base, head): a bare clone whose head commit edits one file, deletes one,
    adds one and renames one."""
    work = tmp_path_factory.mktemp("work")
    _git(work, "init", "-q", "-b", "main")
    for name, text in {"a.py": "a = 1\n", "b.py": "b = 1\n", "src/old_name.py": "x = 1\n"}.items():
        (work / name).parent.mkdir(parents=True, exist_ok=True)
        (work / name).write_text(text)
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "base")
    base = _git(work, "rev-parse", "HEAD")
    (work / "a.py").write_text("a = 2\n")
    (work / "b.py").unlink()
    (work / "c.py").write_text("c = 1\n")
    _git(work, "mv", "src/old_name.py", "src/new_name.py")
    _git(work, "add", "-A")
    _git(work, "commit", "-qm", "head")
    head = _git(work, "rev-parse", "HEAD")
    bare = tmp_path_factory.mktemp("mirror") / "app.git"
    _git(work, "clone", "-q", "--bare", str(work), str(bare))
    return str(bare), base, head


class _Store:
    """The namespace's indexed head, and the shared cache's rows and the reads of them."""

    def __init__(self, head: str = "") -> None:
        self.head = head
        self.rows: dict[tuple[str, str, str, str], str] = {}
        self.inserts: list[str] = []
        self.reads: list[str] = []

    async def get_state(self, org: str, ns: str, key: str) -> str:
        assert key == "git_head"
        return self.head

    async def commit_cache_row(self, org: str, ns: str, key: str, *, commit: str) -> str | None:
        self.reads.append(commit)
        return self.rows.get((org, ns, key, commit))

    async def insert_commit_cache_row(
        self, org: str, ns: str, key: str, *, commit: str, kind: str, payload: str
    ) -> None:
        assert kind == "changed_paths"
        self.inserts.append(payload)
        self.rows[(org, ns, key, commit)] = payload


class _Git:
    """Counts the git calls the handler makes, forwarding them to the real ones."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.timeouts: list[float | None] = []

    async def missing_commits(self, git_dir: str, shas: list[str], **kw: Any) -> list[str]:
        self.calls.append("missing_commits")
        self.timeouts.append(kw.get("timeout_s"))
        return await _REAL_MISSING(git_dir, shas, **kw)

    async def diff_name_only(self, git_dir: str, base: str, head: str, **kw: Any) -> list[str]:
        self.calls.append("diff_name_only")
        self.timeouts.append(kw.get("timeout_s"))
        return await _REAL_DIFF(git_dir, base, head, **kw)


_REAL_MISSING = gitrepo.missing_commits
_REAL_DIFF = gitrepo.diff_name_only


@pytest.fixture
def store(monkeypatch: pytest.MonkeyPatch) -> _Store:
    stub = _Store()
    monkeypatch.setattr(cp, "CodeRepo", lambda: stub)
    monkeypatch.setattr(commit_cache, "CodeRepo", lambda: stub)
    monkeypatch.setattr(cp, "require_code_intel", lambda: None)
    monkeypatch.setattr(cp, "repo_for_namespace", lambda org, ns: ENTRY)
    return stub


@pytest.fixture
def git(monkeypatch: pytest.MonkeyPatch) -> _Git:
    spy = _Git()
    monkeypatch.setattr(gitrepo, "missing_commits", spy.missing_commits)
    monkeypatch.setattr(gitrepo, "diff_name_only", spy.diff_name_only)
    return spy


def _on_mirror(monkeypatch: pytest.MonkeyPatch, git_dir: str) -> list[dict[str, Any]]:
    """`history_dir` answers `git_dir` (or '' with a gap); returns the calls it got."""
    asked: list[dict[str, Any]] = []

    async def history_dir(cfg: Any, **kw: Any) -> tuple[str, str]:
        assert cfg is ENTRY
        asked.append(kw)
        return (git_dir, "") if git_dir else ("", "no_git_mirror: app not on this host yet")

    monkeypatch.setattr(cp, "history_dir", history_dir)
    return asked


async def _ask(base: str, as_of: str = "") -> CodeChangedPathsOutput:
    return await cp.handle_code_changed_paths(
        CodeChangedPathsInput(org=ORG, namespace=NS, base_commit=base, as_of=as_of)
    )


async def test_the_paths_between_two_commits_are_sorted_with_a_rename_under_both_names(
    store, git, mirror, monkeypatch
):
    git_dir, base, head = mirror
    asked = _on_mirror(monkeypatch, git_dir)
    out = await _ask(base, head)
    assert out.model_dump() == {
        "known": True,
        "reason": "",
        "base_commit": base,
        "as_of": head,
        "paths": ["a.py", "b.py", "c.py", "src/new_name.py", "src/old_name.py"],
        "count": 5,
        "truncated": False,
    }
    # A read that starts no clone, which fetches a missing head in the background.
    assert asked == [{"head": head, "clone": False}]
    # Each git call is bounded below the op's budget: 1.2 s with no request bound.
    assert git.timeouts == [1.2, 1.2]


async def test_each_git_call_is_bounded_by_the_time_left_when_it_starts(
    store, git, mirror, monkeypatch
):
    git_dir, base, head = mirror
    _on_mirror(monkeypatch, git_dir)
    left = iter([1.4, 0.5])
    monkeypatch.setattr(cp, "request_time_left_s", lambda op: next(left))
    assert (await _ask(base, head)).known
    # The diff gets what the cat-file left of the budget, not the cat-file's own bound.
    assert git.timeouts == [1.2, 0.4]


async def test_a_base_at_the_indexed_commit_is_known_with_no_git_call(store, git, monkeypatch):
    asked = _on_mirror(monkeypatch, "/nowhere")
    out = await _ask("a" * 40, "a" * 40)
    assert (out.known, out.paths, out.count, out.as_of) == (True, [], 0, "a" * 40)
    assert asked == [] and git.calls == []


async def test_an_empty_as_of_is_the_namespaces_indexed_head(store, git, mirror, monkeypatch):
    git_dir, base, head = mirror
    _on_mirror(monkeypatch, git_dir)
    store.head = head
    out = await _ask(base)
    assert out.known and out.as_of == head and out.count == 5


async def test_a_namespace_with_no_indexed_head_answers_as_of_unknown(store, git, monkeypatch):
    asked = _on_mirror(monkeypatch, "/nowhere")
    out = await _ask("a" * 40)
    assert out.model_dump() == {
        "known": False,
        "reason": "as_of_unknown",
        "base_commit": "a" * 40,
        "as_of": "",
        "paths": [],
        "count": 0,
        "truncated": False,
    }
    assert asked == [] and git.calls == []


@pytest.mark.parametrize(
    ("which", "reason"), [("base", "base_unknown"), ("as_of", "as_of_unknown")]
)
async def test_a_commit_the_mirror_lacks_is_named(store, git, mirror, monkeypatch, which, reason):
    git_dir, base, head = mirror
    _on_mirror(monkeypatch, git_dir)
    out = await _ask(UNKNOWN, head) if which == "base" else await _ask(base, UNKNOWN)
    assert (out.known, out.reason, out.paths, out.count) == (False, reason, [], 0)
    assert git.calls == ["missing_commits"]  # no diff of a commit git does not hold


async def test_no_mirror_on_this_host_answers_no_mirror(store, git, monkeypatch):
    _on_mirror(monkeypatch, "")
    out = await _ask("a" * 40, "b" * 40)
    assert (out.known, out.reason, out.as_of) == (False, "no_mirror", "b" * 40)
    assert git.calls == []


async def test_a_git_failure_answers_no_mirror_and_says_so(store, mirror, monkeypatch):
    git_dir, base, head = mirror
    _on_mirror(monkeypatch, git_dir)

    async def timed_out(*a: Any, **kw: Any) -> list[str]:
        raise gitrepo.GitTimedOut(f"git diff --name-only timed out in {git_dir}")

    monkeypatch.setattr(gitrepo, "diff_name_only", timed_out)
    degradations.begin()
    out = await _ask(base, head)
    assert (out.known, out.reason, out.paths) == (False, "no_mirror", [])
    # the note names the failure's kind, never git's text (it can name a host path)
    assert degradations.current() == ["code_changed_paths: git_failed (GitTimedOut)"]


async def test_more_paths_than_the_cap_list_none(store, git, mirror, monkeypatch):
    git_dir, base, head = mirror
    _on_mirror(monkeypatch, git_dir)
    monkeypatch.setattr(cp, "CHANGED_PATHS_CAP", 3)
    out = await _ask(base, head)
    assert (out.known, out.reason, out.truncated, out.paths, out.count) == (
        False,
        "capped",
        True,
        [],
        0,
    )
    assert store.inserts == []  # a list of nothing is not shared


async def test_only_a_complete_list_reaches_the_shared_cache(store, git, mirror, monkeypatch):
    git_dir, base, head = mirror
    _on_mirror(monkeypatch, git_dir)
    await _ask(UNKNOWN, head)
    await _ask(base, UNKNOWN)
    assert store.inserts == []
    known = await _ask(base, head)
    assert [CodeChangedPathsOutput.model_validate_json(p) for p in store.inserts] == [known]


async def test_a_second_call_is_served_by_the_process_cache(store, git, mirror, monkeypatch):
    git_dir, base, head = mirror
    asked = _on_mirror(monkeypatch, git_dir)
    first = await _ask(base, head)
    assert store.reads == [head]  # the first call's miss
    second = await _ask(base, head)
    assert second == first
    assert git.calls == ["missing_commits", "diff_name_only"] and len(asked) == 1
    assert store.reads == [head], "the second call reads no shared row"


async def test_another_replica_is_served_by_the_shared_cache(store, git, mirror, monkeypatch):
    git_dir, base, head = mirror
    _on_mirror(monkeypatch, git_dir)
    first = await _ask(base, head)
    cp._KNOWN_L1.clear()  # another process: its own cache is empty
    git.calls.clear()
    assert await _ask(base, head) == first
    assert git.calls == []


async def test_an_answer_that_lists_nothing_is_kept_one_minute(store, git, mirror, monkeypatch):
    git_dir, _base, head = mirror
    _on_mirror(monkeypatch, git_dir)
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(ttl_cache, "time", clock)
    assert (await _ask(UNKNOWN, head)).reason == "base_unknown"
    clock.advance(59)
    assert (await _ask(UNKNOWN, head)).reason == "base_unknown"
    assert git.calls == ["missing_commits"]
    clock.advance(2)
    await _ask(UNKNOWN, head)
    assert git.calls == ["missing_commits", "missing_commits"]


def test_mcp_neither_lists_nor_calls_it_and_says_why() -> None:
    """The code hook calls it over HTTP; an agent on MCP is told there is nothing to call,
    whatever the deployment serves of the code upload ops."""
    from server.operations import toolsets
    from server.transport import mcp_op

    assert toolsets.hidden_from_mcp(cp.OP, code_upload_tools=True)
    assert mcp_op.hidden_refusal(cp.OP, None) == {
        "error": "code.changed_paths exists but is not callable on this MCP connection",
        "code": "OP_NOT_ON_MCP",
        "instead": "the code hook asks which files changed between two commits; nothing to call",
    }


def test_a_commit_is_forty_lowercase_hex_characters() -> None:
    from pydantic import ValidationError

    for bad in ("", "a" * 39, "A" * 40, "g" * 40, "HEAD"):
        with pytest.raises(ValidationError):
            CodeChangedPathsInput(base_commit=bad)
    for bad in ("a" * 39, "HEAD", "B" * 40):
        with pytest.raises(ValidationError):
            CodeChangedPathsInput(base_commit="a" * 40, as_of=bad)
    assert CodeChangedPathsInput(base_commit="a" * 40).as_of == ""


_SHAS = ("a" * 40, "b" * 40, "c" * 40)


@settings(max_examples=150, derandomize=True, database=None, print_blob=True, deadline=None)
@given(
    head=st.sampled_from(("", *_SHAS)),
    base=st.sampled_from(_SHAS),
    as_of=st.sampled_from(("", *_SHAS)),
    mirrored=st.booleans(),
    missing=st.sets(st.sampled_from(_SHAS)),
    failing=st.sampled_from((None, "missing_commits", "diff_name_only")),
    diff=st.lists(st.sampled_from(("a.py", "b.py", "c.py", "d/e.py", "f.py")), unique=True),
)
def test_known_holds_exactly_when_the_list_is_complete(
    head: str,
    base: str,
    as_of: str,
    mirrored: bool,
    missing: set[str],
    failing: str | None,
    diff: list[str],
) -> None:
    """Whatever the mirror holds or git does, `known` is true exactly when `paths` is
    every path git lists, sorted and once each, and only such an answer is shared."""
    ttl_cache.clear_all()
    store = _Store(head)

    async def history_dir(cfg: Any, **kw: Any) -> tuple[str, str]:
        return ("/mirror", "") if mirrored else ("", "no_git_mirror: app")

    async def missing_commits(git_dir: str, shas: list[str], **kw: Any) -> list[str]:
        if failing == "missing_commits":
            raise gitrepo.GitError("cat-file failed")
        return [s for s in shas if s in missing]

    async def diff_name_only(git_dir: str, a: str, b: str, **kw: Any) -> list[str]:
        if failing == "diff_name_only":
            raise gitrepo.GitError("diff failed")
        return diff[: kw["limit"]]

    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(cp, "CodeRepo", lambda: store)
        mp.setattr(commit_cache, "CodeRepo", lambda: store)
        mp.setattr(cp, "require_code_intel", lambda: None)
        mp.setattr(cp, "repo_for_namespace", lambda org, ns: ENTRY)
        mp.setattr(cp, "history_dir", history_dir)
        mp.setattr(gitrepo, "missing_commits", missing_commits)
        mp.setattr(gitrepo, "diff_name_only", diff_name_only)
        mp.setattr(cp, "CHANGED_PATHS_CAP", 4)
        out = asyncio.run(_ask(base, as_of))
    compared = as_of or head
    assert out.base_commit == base and out.as_of == compared
    complete = sorted(diff)
    if out.known:
        assert out.reason == "" and not out.truncated
        assert out.paths == ([] if base == compared else complete)
        assert out.count == len(out.paths)
    else:
        assert out.reason != "" and out.paths == [] and out.count == 0
        assert out.truncated == (out.reason == "capped")
    # a list is known exactly when one could be read in full
    readable = bool(compared) and (
        base == compared
        or (mirrored and failing is None and not {base, compared} & missing and len(diff) <= 4)
    )
    assert out.known == readable
    shared = [CodeChangedPathsOutput.model_validate_json(p) for p in store.inserts]
    assert shared == ([out] if out.known and base != compared else [])
