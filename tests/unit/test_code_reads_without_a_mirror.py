"""A process without an entry's mirror starts no git for the entry outside the
index-building pass, and a read that serves without the mirror says why in the gate's
words (`mirrors.history_dir`): the mirror is not on this host, or the host keeps none
(LOOM_GIT_HISTORY=none). None of these reads starts the clone either."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest

from server.code.app.index import bootstrap, mirrors
from server.observability import degradations
from server.settings import settings

ORG, NS = "acme", "code-x"
MERGE, HEAD = "c" * 40, "d" * 40


@pytest.fixture(autouse=True)
def _an_entry_whose_mirror_is_not_here(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> Iterator[None]:
    """The scalar entry acme/code-x, with a remote this host may clone and no mirror
    directory. A subprocess or a clone the test starts is recorded and fails it."""
    started: list[Any] = []

    async def spawn(*argv: Any, **kw: Any) -> Any:
        started.append(argv)
        raise AssertionError(f"a subprocess started: {argv}")

    async def clone(cfg: Any, **kw: Any) -> str:
        started.append(("clone", cfg.git_dir))
        return "refused: a test"

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(bootstrap, "clone_mirror", clone)
    monkeypatch.setattr(bootstrap, "_MIRROR_JOBS", {})
    for name, value in {
        "code_intel_enabled": True,
        "code_org": ORG,
        "code_namespace": NS,
        "code_repo": "acme/x",
        "code_git_dir": str(tmp_path / "x.git"),
        "code_git_remote": "https://example.invalid/acme/x.git",
        "code_git_branch": "main",
        "code_path_prefixes": "",
        "code_github_token": "",
    }.items():
        monkeypatch.setattr(settings, name, value)
    degradations.begin()
    yield
    assert not started, f"started without a mirror: {started}"


@pytest.fixture(params=["absent", "none"])
def gap(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    """The two hosts without the mirror, and what the gate answers on each."""
    if request.param == "none":
        monkeypatch.setattr(settings, "git_history", "none")
        return mirrors.NO_GIT_HISTORY
    return f"no_git_mirror: {ORG}/{NS} not on this host yet"


async def test_recent_commits_are_listed_without_subject_and_time_and_say_why(
    gap: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.api.models_status import CodeRecentCommitsInput
    from server.code.app import index_status

    class Repo:
        async def recent_indexed_commits(self, org: str, ns: str, *, limit: int) -> list[Any]:
            return [{"commit": "a" * 40, "ingested_at": None, "files": 2, "pr_number": 7}]

    monkeypatch.setattr(index_status, "CodeRepo", Repo)
    index_status.reset_repo_status_cache()
    try:
        out = await index_status.handle_code_recent_commits(
            CodeRecentCommitsInput(org=ORG, namespace=NS, limit=5)
        )
    finally:
        index_status.reset_repo_status_cache()
    [row] = out.rows
    assert (row.commit, row.subject, row.committed_at, row.files) == ("a" * 40, "", "", 2)
    assert degradations.current() == [f"git_mirror: commit_meta_unread ({gap})"]


async def test_a_source_range_left_unavailable_says_why(
    gap: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from server.code.api.models_read import CodeReadInput
    from server.code.app import read

    class Repo:
        async def file_rows_for_paths(self, org: str, ns: str, paths: list[str]) -> Any:
            row = {"indexed_commit": HEAD, "blob_sha": "b" * 40, "chunk_count": 1, "lang": "py"}
            return {"src/a.py": row}

    async def as_of(*_: Any) -> dict[str, Any]:
        return {}

    monkeypatch.setattr(read, "CodeRepo", Repo)
    monkeypatch.setattr(read, "index_as_of", as_of)
    monkeypatch.setattr(read, "schedule_code_trace", lambda **row: None)
    out = await read.handle_code_read(
        CodeReadInput(org=ORG, namespace=NS, ranges=["src/a.py:1-2", "src/gone.py:1"])
    )
    indexed, unknown = out.results
    assert (indexed.status, indexed.windows, indexed.indexed_commit) == ("unavailable", [], HEAD)
    assert unknown.status == "not_indexed"  # no file row: the mirror is not why
    assert degradations.current() == [f"git_mirror: source_unread ({gap})"]


async def test_a_merged_prs_brief_is_built_from_the_ledger_alone_and_says_why(
    gap: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ledger names the PR, its merge commit and its files: the build reads no diff
    and no drift, names both with the gap, and is served unstored, for a host with the
    mirror to build and store."""
    from server.code.app import review_brief as h
    from server.code.app.index import review_brief_build as rbb

    built: list[Any] = []

    async def build_brief(inp: Any, **kw: Any) -> dict[str, Any]:
        built.append(inp)
        return {"pr_number": inp.pr_number, "merge_sha": inp.merge_sha, "sections": {}}

    class Repo:
        inserted: list[str] = []

        async def pr_merge_facts(self, org: str, ns: str, **kw: Any) -> dict[str, Any]:
            return {"pr_number": 7, "merge_sha": MERGE, "files": ["src/a.cpp"], "author": "dev"}

        async def get_state(self, org: str, ns: str, key: str) -> str:
            return HEAD

        async def insert_rows(self, table: str, rows: list[Any]) -> None:
            self.inserted.append(table)

    monkeypatch.setattr(rbb, "build_brief", build_brief)
    repo = Repo()
    brief = await h._build_on_miss(  # type: ignore[arg-type]
        repo, ORG, NS, pr_number=7, merge_sha="", store=True, history_at_merge=False
    )
    [inp] = built
    assert brief.source == "built" and brief.payload is not None
    assert brief.payload["stored"] is False and repo.inserted == []
    assert (inp.changed_paths, inp.diff, inp.parent_sha) == (["src/a.cpp"], "", "")
    assert inp.drift_failed == inp.diff_failed == f"git_diff:{gap.split(':', 1)[0]}"
    # the history names the one cause once
    assert rbb._touched_failed(inp, {"symbols": {}}) == [inp.diff_failed]
    assert degradations.current() == [
        f"git_mirror: diff_unread ({gap})",
        f"git_mirror: drift_unread ({gap})",
    ]


async def test_a_guidance_reads_ancestry_check_starts_no_git(gap: str) -> None:
    """The link's commit is not known to be in the checkpoint's history, as for any
    commit git cannot place: its guidance reads `unknown`, and nothing is noted."""
    from server.memory.app import code_link_reads

    link: Any = {"code_namespace": NS, "checked_commit": "a" * 40, "covered": 1}
    kept = await code_link_reads._on_history(ORG, {NS: (HEAD, set())}, [link])
    assert kept == {(NS, "a" * 40): False}
    assert degradations.current() == []


async def test_a_link_pass_is_told_why_this_host_has_no_mirror(gap: str) -> None:
    from server.code.app import memory_links

    assert await memory_links.mirror_gap(ORG, NS) == gap
