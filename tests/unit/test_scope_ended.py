"""When a memory kept for one session or one branch has ended (`scope_ended`): a session
lineage idle past `memory_session_scope_idle_seconds`, a branch whose pull request merged
at or after the row was written, in a repository the caller may read. The explicit reads
label what ended; the automatic surfaces read no run and no pull request for it. Reads
go through `RecordingCH`, the clock is `scope_ended.naive_utc_now`."""

from __future__ import annotations

import ast
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS
from typing import Any

import pytest

from server.auth.jwt import AuthInfo
from server.clients import forgejo, github
from server.code.workers.pr_history import pr_rows
from server.core import ttl_cache
from server.identity.domain.read_scope import WHOLE_NAMESPACE, ReadFilters, read_filters_bound
from server.memory.api.models_crud import MemoryListInput, MemoryListOutput, _MemoryListEntry
from server.memory.api.models_search import MemorySearchInput, MemorySearchOutput, _MemorySearchHit
from server.memory.app import scope_ended, serve_line
from server.memory.app.search.guidance import attach_stage
from server.memory.domain import fact_scope
from server.memory.domain.fact_scope import ServeLine
from server.memory.domain.request_repo import (
    set_request_branch,
    set_request_lineage,
    set_request_repo,
)
from server.memory.store import reads
from server.memory.store import scope_ended as store
from server.observability import degradations
from server.settings import settings
from tests.unit.ch_fake import RecordingCH
from tests.unit.clickhouse_local import CLICKHOUSE, LocalCH, ddl
from tests.unit.principals import acting_as, principal

ROOT = Path(__file__).resolve().parents[2]
NOW = datetime(2026, 12, 12, 12, 0, 0)
REPO = "0123456789"
REPO_TAG = f"repo:{REPO}"
BRANCH_TAGS = ["scope:branch", "branch:feat/x", REPO_TAG]
LINE = ServeLine(lineage="s-here", repo=REPO, branch="feat/y")


def _run(
    hours_ago: float, *, active: int = 0, goal: str = "fix flaky test", **more: Any
) -> dict[str, Any]:
    return {
        "active": active,
        "last_at": NOW - timedelta(hours=hours_ago),
        "goal": goal,
        "run_user": "u1",
        "off_record": False,
        **more,
    }


def _head(sql: str) -> str:
    """A rows read's statement up to where the read scope goes in."""
    return sql.split("{scope}")[0]


class World(NS):
    ch: RecordingCH
    runs: dict[str, dict[str, Any] | list[dict[str, Any]]]
    merges: dict[str, datetime]
    memory: list[dict[str, Any]]
    readable: set[str]


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> World:
    """loom.agent_runs as `runs` (by lowercased session id: one session's aggregate, or
    one aggregate a user), loom.code_pr_history as `merges` (branch -> merged at) in the
    code namespace `code-ns` that indexes `REPO` and the caller may read (`readable`), and
    loom.memory's session and branch rows as `memory`; the time is `NOW`. The runs read
    answers the fold of the aggregates inside the read scope its statement binds."""
    w = World(runs={}, merges={}, memory=[], readable={"code-ns"})

    def runs(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        user, session = params.get("scope_uid"), params.get("scope_sid")
        out = []
        for s in params["sids"]:
            held = w.runs.get(s, []) if session in (None, s) else []
            inside = [
                r
                for r in (held if isinstance(held, list) else [held])
                if user in (None, r["run_user"])
            ]
            if inside:
                newest = max(inside, key=lambda r: r["last_at"])
                active = sum(r["active"] for r in inside)
                out.append({"sid": fact_scope.ascii_lower(s), **newest, "active": active})
        return out

    def merges(_sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert params["ns"] == "code-ns"
        return [
            {"branch": b, "pr": 12, "last_merged_at": w.merges[b]}
            for b in params["names"]
            if b in w.merges
        ]

    async def readable_namespaces(_org: str, namespaces: set[str]) -> set[str]:
        return namespaces & w.readable

    w.ch = (
        RecordingCH()
        .on(_head(store._SESSION_RUNS_SQL), runs)
        .on("FROM loom.code_pr_history", merges)
        .on(_head(store._SCOPED_LINES_SQL), lambda _sql, _params: w.memory)
        .on(_head(store._OWN_SCOPED_SQL), lambda _sql, _params: w.memory)
    )
    w.ch.install(monkeypatch)
    monkeypatch.setattr(scope_ended, "naive_utc_now", lambda: NOW)
    monkeypatch.setattr(
        scope_ended,
        "code_namespace_for",
        lambda _o, _ns, tags: "code-ns" if REPO_TAG in tags else "",
    )
    monkeypatch.setattr(scope_ended, "readable_namespaces", readable_namespaces)
    monkeypatch.setattr(settings, "memory_session_scope_idle_seconds", 86400)
    return w


def _hit(
    key: str, tags: list[str], session: str = "-", created_at: str = "2026-12-01T09:00:00"
) -> _MemorySearchHit:
    hit = _MemorySearchHit(
        memory_key=key,
        memory_type="semantic",
        content_excerpt=f"text of {key}",
        distance=0.1,
        similarity=0.9,
        created_at=created_at,
    )
    hit._row_tags = tuple(tags)
    hit._row_identity = ("a", "-", session)
    attach_stage(hit, {})
    return hit


async def _mark(hits: list[Any], line: ServeLine = LINE, op: str = "memory.search") -> None:
    await scope_ended.mark_ended("o", "ns", hits, line, op=op)


async def test_idle_lineage_ends(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    world.runs["s-old"] = _run(25)
    world.runs["s-new"] = _run(23)
    old = _hit("old_note", ["scope:session"], "S-OLD")
    recent = _hit("recent_note", ["scope:session"], "s-new", "2026-12-11T10:00:00")
    # A row whose session had no run (written through the API) never ends.
    no_runs = _hit("no_runs", ["scope:session"], "s-api")
    own = _hit("own_note", ["scope:session"], "s-here")
    everywhere = _hit("everywhere", [])
    await _mark([old, recent, no_runs, own, everywhere])

    assert old.fact_scope_ended and old.fact_scope_label == "(session ended)"
    assert not recent.fact_scope_ended
    assert recent.fact_scope_label == '(applies to: session of 11 Dec, "fix flaky test")'
    assert not no_runs.fact_scope_ended and no_runs.fact_scope_label == ""
    # A row on the request's line and an everywhere row ask for no run.
    assert not own.fact_scope_ended and not everywhere.fact_scope_ended
    # A session is asked for as its row stores it and lowercased.
    (read,) = world.ch.statements("FROM loom.agent_runs")
    assert read.params["sids"] == ["S-OLD", "s-api", "s-new", "s-old"]
    assert not world.ch.statements("FROM loom.code_pr_history")

    # The idle time is the setting's; the boundary has ended.
    ttl_cache.clear_all()
    monkeypatch.setattr(settings, "memory_session_scope_idle_seconds", 25 * 3600)
    at_boundary = _hit("old_note", ["scope:session"], "s-old")
    await _mark([at_boundary])
    assert at_boundary.fact_scope_ended
    ttl_cache.clear_all()
    monkeypatch.setattr(settings, "memory_session_scope_idle_seconds", 26 * 3600)
    before = _hit("old_note", ["scope:session"], "s-old")
    await _mark([before])
    assert not before.fact_scope_ended


async def test_reopened_run_not_ended(world: World) -> None:
    world.runs["s-first"] = _run(72)
    world.runs["s-second"] = _run(1, active=1)
    first = _hit("first", ["scope:session"], "s-first")
    # A later session of the lineage, after a /clear: its row names the lineage.
    later = _hit("later", ["scope:session", "lineage:s-first"], "s-second")
    await _mark([first, later])
    # One open run anywhere in the lineage keeps every row of it.
    assert not first.fact_scope_ended and not later.fact_scope_ended
    (read,) = world.ch.statements("FROM loom.agent_runs")
    assert read.params["sids"] == ["s-first", "s-second"]

    def both() -> list[_MemorySearchHit]:
        return [
            _hit("first", ["scope:session"], "s-first"),
            _hit("later", ["scope:session", "lineage:s-first"], "s-second"),
        ]

    # The runs are read once a minute: a run closing shows after the cache period.
    world.runs["s-second"] = _run(48)
    again = both()
    await _mark(again)
    assert not any(h.fact_scope_ended for h in again)
    assert len(world.ch.statements("FROM loom.agent_runs")) == 1
    ttl_cache.clear_all()
    await _mark(again)
    assert all(h.fact_scope_ended for h in again)

    # A run opened again in the lineage serves its rows again.
    ttl_cache.clear_all()
    world.runs["s-first"] = _run(0, active=1)
    reopened = both()
    await _mark(reopened)
    assert not any(h.fact_scope_ended for h in reopened)


async def test_merged_branch_out_of_line_on_branch(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    merged_at = NOW - timedelta(days=2)
    world.merges["feat/x"] = merged_at
    set_request_repo(REPO_TAG)
    set_request_branch("feat/x")
    set_request_lineage("s-here")
    monkeypatch.setattr(serve_line, "session_owner", lambda: "")
    line = await serve_line.current_serve_line("o", "ns")
    assert line == ServeLine(
        lineage="s-here", repo=REPO, branch="feat/x", branch_merged_at=merged_at
    )
    # Once a minute per branch: the next request reads nothing.
    assert await serve_line.current_serve_line("o", "ns") == line
    (read,) = world.ch.statements("FROM loom.code_pr_history")
    assert read.params["names"] == ["feat/x"]
    assert fact_scope.in_line_params(line)["fs_merged_at"] == merged_at

    # An automatic surface serves the branch's rows written after the merge only.
    rows = [
        {
            "memory_key": "before",
            "tags": BRANCH_TAGS,
            "session_id": "-",
            "created_at": "2026-12-09T09:00:00",
        },
        {
            "memory_key": "after",
            "tags": BRANCH_TAGS,
            "session_id": "-",
            "created_at": "2026-12-11T09:00:00",
        },
    ]
    serve_line.drop_out_of_line(rows, line, op="memory.for_file", surface="for_file")
    assert [r["memory_key"] for r in rows] == ["after"]

    # memory.search labels the row written before the merge as merged.
    before = _hit("before", BRANCH_TAGS, created_at="2026-12-09T09:00:00")
    after = _hit("after", BRANCH_TAGS, created_at="2026-12-11T09:00:00")
    serve_line.mark_hits("o", [before, after], line)
    await _mark([before, after], line)
    assert before.fact_scope_ended and before.fact_scope_label == "(branch feat/x merged)"
    assert not after.fact_scope_ended and after.fact_scope_label == "(branch feat/x only)"

    # A repository no code namespace indexes reads no pull request and ends nothing.
    ttl_cache.clear_all()
    set_request_repo("repo:9999999999")
    assert (await serve_line.current_serve_line("o", "ns")).branch_merged_at is None
    assert len(world.ch.statements("FROM loom.code_pr_history")) == 1


async def test_branch_of_an_unreadable_repository_never_merges(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A caller that may not read the repository's code namespace learns nothing of its
    pull requests: no merge is read, the branch's rows stay served on it, no label says
    merged, `applies="ended"` lists none of them and the weekly count leaves them out."""
    world.merges["feat/x"] = NOW - timedelta(days=2)
    world.readable = set()
    set_request_repo(REPO_TAG)
    set_request_branch("feat/x")
    monkeypatch.setattr(serve_line, "session_owner", lambda: "")
    line = await serve_line.current_serve_line("o", "ns")
    assert line.branch == "feat/x" and line.branch_merged_at is None
    before = {"tags": BRANCH_TAGS, "session_id": "-", "created_at": "2026-12-09T09:00:00"}
    assert serve_line.on_line(before, line)

    off_line = ServeLine(lineage="s-here", repo=REPO, branch="feat/y")
    hit = _hit("before", BRANCH_TAGS, created_at="2026-12-09T09:00:00")
    serve_line.mark_hits("o", [hit], off_line)
    await _mark([hit], off_line)
    assert not hit.fact_scope_ended and hit.fact_scope_label == "(branch feat/x only)"

    world.memory = [
        {
            "lineage": "s-x",
            "session_id": "s-x",
            "repo_tag": REPO_TAG,
            "branch_tag": "branch:feat/x",
            "is_session": False,
        }
    ]
    assert await scope_ended.ended_filter("o", "ns") == ([], [])
    world.memory = [
        {
            "memory_key": "before",
            "session_id": "s-x",
            "lineage": "s-x",
            "tags": BRANCH_TAGS,
            "created_at": NOW - timedelta(days=3),
        }
    ]
    monkeypatch.setattr(scope_ended, "session_owner", lambda: "human:dana@example.com")
    counted = await scope_ended.scoped_ended("o", "ns", NOW - timedelta(days=7))
    assert counted is not None and counted.count == 0
    assert not world.ch.statements("FROM loom.code_pr_history")


async def test_concurrent_lines_share_one_merge_read(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The sections of one context.pack ask for the request's line together: a cold merge
    entry is read once."""
    import asyncio

    from server.code.app import memory_links

    asked: list[list[str]] = []

    async def branch_states(_org: str, _cns: str, names: list[str]) -> dict[str, Any]:
        asked.append(names)
        await asyncio.sleep(0)  # the read is in flight while the others ask
        return {"feat/x": {"pr": 12, "last_merged_at": NOW - timedelta(days=1)}}

    monkeypatch.setattr(memory_links, "branch_states", branch_states)
    set_request_repo(REPO_TAG)
    set_request_branch("feat/x")
    monkeypatch.setattr(serve_line, "session_owner", lambda: "")
    lines = await asyncio.gather(*(serve_line.current_serve_line("o", "ns") for _ in range(4)))
    assert {ln.branch_merged_at for ln in lines} == {NOW - timedelta(days=1)}
    assert asked == [["feat/x"]]
    assert not scope_ended._reading


def _pr(head_repo: int | None, base_repo: int = 7) -> dict[str, Any]:
    return {
        "number": 12,
        "title": "Fix the flaky test",
        "body": "",
        "user": {"login": "dana"},
        "labels": [],
        "merge_commit_sha": "abc",
        "created_at": "2026-12-01T09:00:00Z",
        "head": {"ref": "feat/x", "repo": None if head_repo is None else {"id": head_repo}},
        "base": {"ref": "main", "repo": {"id": base_repo}},
    }


async def _no_files(*_a: Any, **_k: Any) -> list[str]:
    return []


async def test_head_ref_from_github_and_forgejo(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(github, "pr_files", _no_files)
    monkeypatch.setattr(forgejo, "pr_files", _no_files)
    merged = datetime(2026, 12, 10, 12, 0)
    for client in (github, forgejo):
        pr = await client._hydrate_pr("o/r", "t", _pr(7), merged, None)
        assert pr.head_ref == "feat/x" and pr.target_branch == "main"
        # The PR history worker stores it.
        (row,) = await pr_rows(None, "o", "code-ns", [pr], repository="o/r")
        assert row["head_ref"] == "feat/x"


async def test_fork_pr_ends_nothing(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    # A fork's PR, and one whose fork was deleted since, name no branch of the repository.
    assert github.pr_head_ref(_pr(8)) == ""
    assert github.pr_head_ref(_pr(None)) == ""
    assert github.pr_head_ref({"head": {"ref": "feat/x"}}) == ""
    monkeypatch.setattr(forgejo, "pr_files", _no_files)
    fork = await forgejo._hydrate_pr("o/r", "t", _pr(8), NOW, None)
    (row,) = await pr_rows(None, "o", "code-ns", [fork], repository="o/r")
    assert row["head_ref"] == ""
    # The merge read asks for the row's branch by name, which a row with no head branch
    # never matches: the branch stays served.
    hit = _hit("note", BRANCH_TAGS)
    await _mark([hit])
    assert not hit.fact_scope_ended
    (read,) = world.ch.statements("FROM loom.code_pr_history")
    assert read.params["names"] == ["feat/x"]


async def test_weekly_count_since(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    since = NOW - timedelta(days=7)
    world.runs.update(
        {
            "s-ended": _run(48),  # ended a day ago
            "s-long-ago": _run(10 * 24),  # ended before `since`
            "s-open": _run(1, active=1),
        }
    )
    world.merges["feat/x"] = NOW - timedelta(days=3)

    def row(key: str, tags: list[str], sid: str, written: datetime) -> dict[str, Any]:
        return {
            "memory_key": key,
            "session_id": sid,
            "lineage": fact_scope.lineage_of(tags, sid),
            "tags": tags,
            "created_at": written,
        }

    world.memory = [
        row("ended_a", ["scope:session"], "s-ended", NOW - timedelta(days=4)),
        row("ended_b", ["scope:session", "lineage:s-ended"], "s-later", NOW - timedelta(days=3)),
        row("long_ago", ["scope:session"], "s-long-ago", NOW - timedelta(days=12)),
        row("open", ["scope:session"], "s-open", NOW - timedelta(days=1)),
        row("merged", BRANCH_TAGS, "s-x", NOW - timedelta(days=5)),
        row("after_merge", BRANCH_TAGS, "s-x", NOW - timedelta(days=1)),
    ]
    monkeypatch.setattr(scope_ended, "session_owner", lambda: "human:dana@example.com")
    monkeypatch.setattr(scope_ended, "writer_actor", lambda: "agent:claude-code")
    set_request_repo(REPO_TAG)
    out = await scope_ended.scoped_ended("o", "ns", since)
    assert out.count == 3 and out.keys == ["ended_a", "ended_b", "merged"]
    (own,) = world.ch.statements("FROM loom.memory")
    assert own.params["actors"] == ["agent:claude-code", "human:dana@example.com"]
    assert own.params["repo_tag"] == REPO_TAG
    # At most one read each of the rows, the runs and the merges.
    assert len(world.ch.statements("FROM loom.agent_runs")) == 1
    assert len(world.ch.statements("FROM loom.code_pr_history")) == 1
    # Since a later time, the merge three days ago is not counted.
    later = await scope_ended.scoped_ended("o", "ns", NOW - timedelta(days=2))
    assert later.keys == ["ended_a", "ended_b"]

    # With no caller to name nothing is read.
    monkeypatch.setattr(scope_ended, "session_owner", lambda: "")
    monkeypatch.setattr(scope_ended, "writer_actor", lambda: "")
    calls = len(world.ch.calls)
    assert (await scope_ended.scoped_ended("o", "ns", since)).count == 0
    assert len(world.ch.calls) == calls


async def test_weekly_keys_are_distinct(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """Each session writes a session key again, under its own row: the weekly count counts
    every row that ended and names each key once, newest first."""
    world.runs.update({"s-a": _run(72), "s-b": _run(48)})
    world.memory = [
        {
            "memory_key": key,
            "session_id": sid,
            "lineage": sid,
            "tags": ["scope:session"],
            "created_at": NOW - timedelta(days=days),
        }
        for key, sid, days in (
            ("test_policy_this_session", "s-b", 2),
            ("release_notes", "s-a", 3),
            ("test_policy_this_session", "s-a", 4),
        )
    ]
    monkeypatch.setattr(scope_ended, "session_owner", lambda: "human:dana@example.com")
    out = await scope_ended.scoped_ended("o", "ns", NOW - timedelta(days=7))
    assert out is not None and out.count == 3
    assert out.keys == ["test_policy_this_session", "release_notes"]


async def test_applies_ended_params(world: World) -> None:
    world.runs.update({"s-ended": _run(48), "s-open": _run(1, active=1)})
    world.merges["feat/x"] = NOW - timedelta(days=3)

    def line(
        lineage: str, sid: str, repo: str = "", branch: str = "", session: bool = True
    ) -> dict[str, Any]:
        return {
            "lineage": lineage,
            "session_id": sid,
            "repo_tag": repo,
            "branch_tag": branch,
            "is_session": session,
        }

    world.memory = [
        line("s-ended", "s-ended"),
        line("s-ended", "s-later"),
        line("s-open", "s-open"),
        line("s-x", "s-x", REPO_TAG, "branch:feat/x", session=False),
        line("s-y", "s-y", REPO_TAG, "branch:feat/y", session=False),
        # A branch row with no branch tag has no branch to look up.
        line("s-z", "s-z", REPO_TAG, "", session=False),
    ]
    ended, merged = await scope_ended.ended_filter("o", "ns")
    assert ended == ["s-ended"]
    assert merged == [(REPO_TAG, "branch:feat/x", NOW - timedelta(days=3))]
    (runs,) = world.ch.statements("FROM loom.agent_runs")
    assert runs.params["sids"] == ["s-ended", "s-later", "s-open"]
    (prs,) = world.ch.statements("FROM loom.code_pr_history")
    assert prs.params["names"] == ["feat/x", "feat/y"]

    where: list[str] = []
    params: dict[str, Any] = {}
    reads.memory_id_where(where, params, applies="ended", ended_lineages=ended, merged=merged)
    assert where == [fact_scope.applies_sql("ended")]
    assert params == {"fs_ended_lineages": ended, "fs_merged": merged}

    # memory.list hands both to its reads; nothing ended lists nothing and reads no row.
    from server.memory.app import query

    ids = await query._memory_id_filter(
        MemoryListInput(org="o", namespace="ns", agent="a", applies="ended")
    )
    assert ids is not None and (ids["ended_lineages"], ids["merged"]) == (ended, merged)
    ttl_cache.clear_all()
    world.runs.clear()
    world.merges.clear()
    assert (
        await query._memory_id_filter(
            MemoryListInput(org="o", namespace="ns", agent="a", applies="ended")
        )
        is None
    )


async def test_ended_filter_failure_is_partial(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("clickhouse down")

    monkeypatch.setattr(scope_ended.store, "scoped_lines", down)
    with degradations.unit():
        assert await scope_ended.ended_filter("o", "ns") == ([], [])
        assert degradations.current() == ["memory.list: fact_scope_unverified (ConnectionError)"]


async def test_session_row_with_no_session_never_ends(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A session row written with no session (`-`) and no `lineage:` tag names no lineage:
    the runs with no session (an SDK's) never end it or lend it a goal. With a `lineage:`
    tag it ends with that lineage alone."""
    world.runs["-"] = _run(48, goal="an SDK run")
    world.runs["s-old"] = _run(48)
    api = _hit("api_note", ["scope:session"], "-")
    await _mark([api])
    assert not api.fact_scope_ended and api.fact_scope_label == ""
    assert not world.ch.statements("FROM loom.agent_runs")

    tagged = _hit("tagged", ["scope:session", "lineage:s-old"], "-")
    await _mark([tagged])
    assert tagged.fact_scope_ended
    (read,) = world.ch.statements("FROM loom.agent_runs")
    assert read.params["sids"] == ["s-old"]

    world.memory = [
        {"lineage": "-", "session_id": "-", "repo_tag": "", "branch_tag": "", "is_session": True}
    ]
    assert await scope_ended.ended_filter("o", "ns") == ([], [])
    world.memory = [
        {
            "memory_key": "api_note",
            "session_id": "-",
            "lineage": "-",
            "tags": ["scope:session"],
            "created_at": NOW - timedelta(days=3),
        }
    ]
    monkeypatch.setattr(scope_ended, "session_owner", lambda: "human:dana@example.com")
    counted = await scope_ended.scoped_ended("o", "ns", NOW - timedelta(days=7))
    assert counted is not None and counted.count == 0


async def test_full_reads_are_noted_or_batched(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A rows read that comes back full makes `applies="ended"` a partial answer; the runs
    are read a bounded number of sessions a statement, so none is cut."""
    monkeypatch.setattr(store, "SCOPED_LINES_LIMIT", 2)
    world.memory = [
        {"lineage": s, "session_id": s, "repo_tag": "", "branch_tag": "", "is_session": True}
        for s in ("s-a", "s-b")
    ]
    with degradations.unit():
        await scope_ended.ended_filter("o", "ns")
        assert degradations.current() == [
            "memory.list: fact_scope_unverified (over 2 scoped lines)"
        ]
    monkeypatch.setattr(store, "_SESSIONS_PER_READ", 2)
    world.runs.update({s: _run(48) for s in ("s-1", "s-2", "s-3")})
    runs = await store.session_runs(
        "o", "ns", {s: [s] for s in ("s-1", "s-2", "s-3")}, WHOLE_NAMESPACE
    )
    assert sorted(runs) == ["s-1", "s-2", "s-3"]
    assert [c.params["sids"] for c in world.ch.statements("FROM loom.agent_runs")][-2:] == [
        ["s-1", "s-2"],
        ["s-3"],
    ]


async def test_weekly_count_failure_is_partial(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A weekly count whose read fails answers no count, so the plugin asks again."""

    async def down(*_a: Any, **_k: Any) -> Any:
        raise ConnectionError("clickhouse down")

    monkeypatch.setattr(scope_ended.store, "own_scoped_rows", down)
    monkeypatch.setattr(scope_ended, "session_owner", lambda: "human:dana@example.com")
    with degradations.unit():
        assert await scope_ended.scoped_ended("o", "ns", NOW - timedelta(days=7)) is None
        assert degradations.current() == ["context.pack: fact_scope_unverified (ConnectionError)"]


async def test_rows_reads_carry_the_read_scope(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A token bounded to one user counts and lists the ended rows of that user only: the
    weekly count's rows read and `applies="ended"`'s lines read both carry its scope."""
    monkeypatch.setattr(
        scope_ended,
        "request_scope",
        lambda: ReadFilters(scope="own_user", user_id="u1", session_id=None),
    )
    monkeypatch.setattr(scope_ended, "session_owner", lambda: "human:dana@example.com")
    await scope_ended.scoped_ended("o", "ns", NOW - timedelta(days=7))
    await scope_ended.ended_filter("o", "ns")
    own, lines = world.ch.statements("FROM loom.memory")
    for read in (own, lines):
        assert "user_id = {scope_uid:String}" in read.sql and "{scope}" not in read.sql
        assert read.params["scope_uid"] == "u1"
    # Under the whole namespace neither carries a user.
    monkeypatch.setattr(scope_ended, "request_scope", lambda: WHOLE_NAMESPACE)
    await scope_ended.ended_filter("o", "ns")
    whole = world.ch.statements("FROM loom.memory")[-1]
    assert "user_id" not in whole.sql and "scope_uid" not in whole.params


async def test_search_op_labels_ended(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    from server.memory.app import query
    from server.memory.app.search import handler

    world.runs["s-old"] = _run(48)
    found = MemorySearchOutput(
        results=[_hit("old_note", ["scope:session"], "s-old"), _hit("everywhere", [])],
        taken_up_results=[_hit("taken_note", ["scope:session"], "s-old")],
        embedding_model="fake",
    )

    async def search(_input: MemorySearchInput) -> MemorySearchOutput:
        return found

    monkeypatch.setattr(handler, "handle_memory_search", search)
    monkeypatch.setattr(handler.scan_ceiling, "refuse_search", lambda *_a: None)
    out = await handler.handle_memory_search_op(
        MemorySearchInput(org="o", namespace="ns", agent="a", query="flaky tests")
    )
    assert [h.fact_scope_ended for h in out.results] == [True, False]
    assert out.taken_up_results and out.taken_up_results[0].fact_scope_ended
    wire = out.results[0].model_dump()
    assert (wire["fact_scope_ended"], wire["fact_scope_label"]) == (True, "(session ended)")
    # An everywhere hit carries none of the scope fields.
    assert "fact_scope_ended" not in out.results[1].model_dump()

    # memory.list marks its entries the same way, without a label.
    entry = _MemoryListEntry(
        memory_key="old_note",
        memory_type="semantic",
        confidence=1.0,
        version=1,
        created_at=NOW - timedelta(days=3),
        tags=["scope:session"],
        session_id="s-old",
    )
    # Only the op marks: procedure.list lists through `handle_memory_list`, which reads no
    # run. An entry of a list at another time keeps the state it had then.
    from server.memory.api.ops_crud import memory_list

    assert memory_list.handler.__wrapped__ is query.handle_memory_list_op  # type: ignore[attr-defined]
    then = entry.model_copy(update={"verdict": "value"})

    async def listed_by(_input: MemoryListInput) -> MemoryListOutput:
        return MemoryListOutput(entries=[entry, then], truncated=False)

    monkeypatch.setattr(query, "handle_memory_list", listed_by)
    listed = await query.handle_memory_list_op(MemoryListInput(org="o", namespace="ns", agent="a"))
    assert [e.fact_scope_ended for e in listed.entries] == [True, False]
    assert listed.entries[0].fact_scope_label == ""

    # Under `applies="ended"` every entry is marked: the filter listed only ended ones,
    # also one whose own session has no run (another session of its lineage ended it).
    other = entry.model_copy(update={"memory_key": "other_session", "session_id": "s-other"})
    calls = len(world.ch.calls)

    async def ended_only(_input: MemoryListInput) -> MemoryListOutput:
        return MemoryListOutput(entries=[other], truncated=False)

    monkeypatch.setattr(query, "handle_memory_list", ended_only)
    listed = await query.handle_memory_list_op(
        MemoryListInput(org="o", namespace="ns", agent="a", applies="ended")
    )
    assert [e.fact_scope_ended for e in listed.entries] == [True]
    assert len(world.ch.calls) == calls


async def test_search_op_reader_block_says_ended(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The search renders `reader_block` before the op marks its hits: a hit the op labels
    is rendered again, so the block says what the hit says."""
    from server.memory.app.search import handler, output

    world.runs["s-old"] = _run(48)
    world.merges["feat/x"] = NOW - timedelta(days=2)

    async def search(settled: MemorySearchInput) -> MemorySearchOutput:
        hits = [
            _hit("old_note", ["scope:session"], "s-old"),
            _hit("branch_note", BRANCH_TAGS),
            _hit("everywhere", []),
        ]
        serve_line.mark_hits("o", hits, await serve_line.current_serve_line("o", "ns"))
        # as `_build_search_output` and `_finish_search_output` leave it
        found = MemorySearchOutput(results=hits, embedding_model="fake")
        found._reader_rows = tuple(hits)
        found._settled_input = settled
        found.reader_block = output._reader_block(hits, settled)
        assert "(branch feat/x only)" in found.reader_block
        return found

    monkeypatch.setattr(handler, "handle_memory_search", search)
    monkeypatch.setattr(handler.scan_ceiling, "refuse_search", lambda *_a: None)
    out = await handler.handle_memory_search_op(
        MemorySearchInput(org="o", namespace="ns", agent="a", query="flaky", render="reader")
    )
    assert [h.fact_scope_label for h in out.results] == [
        "(session ended)",
        "(branch feat/x merged)",
        "",
    ]
    block = out.reader_block
    assert "(session ended) text of old_note" in block
    assert "(branch feat/x merged) text of branch_note" in block
    assert "only)" not in block and "applies to" not in block
    assert "text of everywhere" in block


async def test_line_read_only_for_a_scoped_item(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With the repository and branch headers the plugins send, an answer with no session
    or branch item reads no merge: the line is read only when an item can be marked."""
    world.merges["feat/y"] = NOW - timedelta(days=1)
    set_request_repo(REPO_TAG)
    set_request_branch("feat/y")
    monkeypatch.setattr(serve_line, "session_owner", lambda: "")
    everywhere = _hit("everywhere", ["topic"])
    person = _hit("theirs", ["scope:person", "person:0123456789abcdef"])
    assert not await serve_line.mark_ended("o", "ns", [everywhere, person], op="memory.search")
    hits = [everywhere, person]
    await serve_line.drop_off_line_search_hits("o", "ns", hits, include_scoped=True)
    assert len(hits) == 2
    assert not world.ch.calls

    # A session item reads the line, and the merge of its branch with it.
    old = _hit("old_note", ["scope:session"], "s-old")
    assert not await serve_line.mark_ended("o", "ns", [everywhere, old], op="memory.search")
    assert len(world.ch.statements("FROM loom.code_pr_history")) == 1


async def test_goal_hidden_outside_read_scope(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    world.runs["s-mine"] = _run(2, run_user="u1", goal='fix (flaky) "test"\n now')
    world.runs["s-theirs"] = _run(2, run_user="u2")
    world.runs["s-off"] = _run(2, run_user="u1", off_record=True)
    monkeypatch.setattr(
        scope_ended,
        "request_scope",
        lambda: ReadFilters(scope="own_user", user_id="u1", session_id=None),
    )
    mine = _hit("mine", ["scope:session"], "s-mine", "2026-12-12T08:00:00")
    theirs = _hit("theirs", ["scope:session"], "s-theirs", "2026-12-12T08:00:00")
    off = _hit("off", ["scope:session"], "s-off", "2026-12-12T08:00:00")
    await _mark([mine, theirs, off])
    assert mine.fact_scope_label == '(applies to: session of 12 Dec, "fix flaky test now")'
    # Another user's goal, and the goal of a run off the record, are not shown.
    assert theirs.fact_scope_label == "" and off.fact_scope_label == ""
    # A later session of a lineage shows the lineage's first session's goal.
    ttl_cache.clear_all()
    later = _hit("later", ["scope:session", "lineage:s-mine"], "s-next", "2026-12-12T08:00:00")
    await _mark([later])
    assert later.fact_scope_label == mine.fact_scope_label


async def test_goal_of_a_mixed_case_lineage(world: World) -> None:
    """memory.set stores a `lineage:` tag as sent, and the runs are keyed by lowercased
    session: a later session of a mixed-case lineage shows its first session's goal."""
    world.runs["s-first"] = _run(2)
    later = _hit("later", ["scope:session", "lineage:S-First"], "s-next", "2026-12-12T08:00:00")
    await _mark([later])
    assert later.fact_scope_label == '(applies to: session of 12 Dec, "fix flaky test")'


# Where `mark_ended` may run: the explicit reads only.
_MARK_CALLERS = {
    "server/memory/app/query.py",
    "server/memory/app/search/handler.py",
    "server/memory/app/serve_line.py",
}


async def test_hot_paths_read_no_runs(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    """context.pack, the default `loom_search` and memory.ask, given an out-of-line
    session hit, send no statement to loom.agent_runs or loom.code_pr_history."""
    import server.llm.client as llm_client
    import server.memory.app.search as search_pkg
    import server.observability.budget as budget
    from server.memory.api.models_ask import MemoryAskInput
    from server.memory.api.models_context import ContextPackInput
    from server.memory.app.ask.handler import handle_memory_ask
    from server.memory.app.context_pack import handle_context_pack
    from tests.unit.checked_pack_fakes import install_pack_target

    world.runs["s-old"] = _run(48)
    set_request_lineage("s-here")

    def found() -> MemorySearchOutput:
        return MemorySearchOutput(
            results=[
                _hit("other_session", ["scope:session"], "s-old"),
                _hit("everywhere", ["topic"]),
            ],
            embedding_model="fake",
        )

    async def search(*_a: Any, **_k: Any) -> MemorySearchOutput:
        return found()

    async def dead(*_a: Any, **_k: Any) -> Any:
        raise RuntimeError("not in this test")

    for target in (
        "server.memory.app.working_memory.handle_working_memory_render",
        "server.memory.app.profile.handle_profile_render",
        "server.memory.app.procedure.handle_procedure_match",
        "server.memory.app.stack.handle_memory_stack",
        "server.knowledge.app.knowledge_search.handle_knowledge_search",
        "server.knowledge.app.conversations.handle_conversation_search",
    ):
        install_pack_target(monkeypatch, target, dead)
    monkeypatch.setattr(search_pkg, "handle_memory_search", search)
    world.ch.strict = False

    pack = await handle_context_pack(
        ContextPackInput(org="o", namespace="ns", agent="a", query="flaky tests", token_budget=2000)
    )
    assert "text of everywhere" in pack.rendered and "text of other_session" not in pack.rendered
    assert pack.scoped_ended is None

    hits = found().results
    await serve_line.drop_off_line_search_hits("o", "ns", hits, include_scoped=False)
    assert [h.memory_key for h in hits] == ["everywhere"]

    async def complete(*_a: Any, **_k: Any) -> Any:
        return NS(text="The tests run [everywhere].", model="fake")

    async def under_cap(*_a: Any, **_k: Any) -> bool:
        return False

    monkeypatch.setattr(
        llm_client, "get_llm_client", lambda: NS(provider="fake", model="fake", complete=complete)
    )
    monkeypatch.setattr(budget, "namespace_over_cap", under_cap)
    await handle_memory_ask(
        MemoryAskInput(org="o", namespace="ns", agent="*", query="Which tests run?")
    )

    # The pack's own run reads (mentor reliance) are not the ended reads.
    ended_reads = (
        _head(store._SESSION_RUNS_SQL),
        _head(store._SCOPED_LINES_SQL),
        _head(store._OWN_SCOPED_SQL),
    )
    assert not [s for s in world.ch.calls if s.sql.startswith(ended_reads)]
    assert not world.ch.statements("loom.code_pr_history")

    # And no other module calls `mark_ended`.
    callers = set()
    for path in (ROOT / "server").rglob("*.py"):
        tree = ast.parse(path.read_text())
        if any(isinstance(n, ast.Attribute) and n.attr == "mark_ended" for n in ast.walk(tree)):
            callers.add(str(path.relative_to(ROOT)))
    assert callers == _MARK_CALLERS


_APP = "server/memory/app/scope_ended.py"
_STORE = "server/memory/store/scope_ended.py"


def _read_in(name: str) -> set[tuple[str, str]]:
    """Where the two `scope_ended` modules and the server modules that name them read
    `name`: each file with the function the read is in ("" at module level)."""
    found: set[tuple[str, str]] = set()

    def visit(node: ast.AST, file: str, inside: str) -> None:
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            inside = node.name
        if (
            (isinstance(node, ast.Attribute) and node.attr == name)
            or (isinstance(node, ast.Name) and node.id == name and isinstance(node.ctx, ast.Load))
            or (isinstance(node, ast.alias) and node.name == name)
        ):
            found.add((file, inside))
        for child in ast.iter_child_nodes(node):
            visit(child, file, inside)

    for path in (ROOT / "server").rglob("*.py"):
        text = path.read_text()
        if name in text and "scope_ended" in f"{path.stem} {text}":
            visit(ast.parse(text), str(path.relative_to(ROOT)), "")
    return found


def test_the_runs_are_read_through_the_request_scope_alone() -> None:
    """loom.agent_runs has one reader here, and one way to it: the store's one runs
    statement is sent by `session_runs`, which `_session_runs` alone calls, which
    `_lineage_runs` alone calls with the request's read scope, asked before anything is
    read."""
    assert _read_in("_SESSION_RUNS_SQL") == {(_STORE, "session_runs")}
    assert _read_in("session_runs") == {(_APP, "_session_runs")}
    assert _read_in("_session_runs") == {(_APP, "_lineage_runs")}

    app, stored = (ast.parse((ROOT / file).read_text()) for file in (_APP, _STORE))
    (lineage_runs,) = [
        n for n in app.body if isinstance(n, ast.AsyncFunctionDef) and n.name == "_lineage_runs"
    ]
    # The first statement after the docstring.
    assert ast.unparse(lineage_runs.body[1]) == "scope = request_scope()"
    handed = [
        [ast.unparse(arg) for arg in n.args]
        for n in ast.walk(app)
        if isinstance(n, ast.Call)
        and ast.unparse(n.func) in ("_session_runs", "store.session_runs")
    ]
    assert len(handed) == 2 and all("scope" in args for args in handed)

    # One statement of the two modules names the table.
    named = [
        n.value
        for n in (*ast.walk(app), *ast.walk(stored))
        if isinstance(n, ast.Constant) and isinstance(n.value, str) and "loom.agent_runs" in n.value
    ]
    assert len(named) == 1 and named[0] in store._SESSION_RUNS_SQL


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_store_reads_on_the_production_tables() -> None:
    """The rows, runs and own-rows reads run on the tables as schema.sql defines them (the
    merge read is the code plane's, tests/unit/test_code_branch_states.py)."""
    ch = LocalCH(
        ddl("memory"),
        ddl("agent_runs"),
        "INSERT INTO loom.memory (org, namespace, memory_key, memory_id, user_id, session_id,"
        " actor, tags, created_at) VALUES"
        " ('o', 'ns', 'a', generateUUIDv4(), 'u1', 'S-One', 'agent:x', ['scope:session'],"
        " '2026-12-01 09:00:00'),"
        " ('o', 'ns', 'b', generateUUIDv4(), 'u1', 'S-Two', 'agent:x',"
        " ['scope:session', 'lineage:s-one'], '2026-12-02 09:00:00'),"
        f" ('o', 'ns', 'c', generateUUIDv4(), 'u2', 's-three', 'agent:y', {BRANCH_TAGS!r},"
        " '2026-12-03 09:00:00'),"
        " ('o', 'ns', 'd', generateUUIDv4(), 'u1', 's-four', 'agent:x', ['topic'],"
        " '2026-12-04 09:00:00')",
        "INSERT INTO loom.agent_runs (org, namespace, run_id, session_id, user_id, status, goal,"
        " started_at, completed_at, metadata) VALUES"
        " ('o', 'ns', 'r1', 's-one', 'u1', 'completed', 'first goal', '2026-12-01 09:00:00',"
        " '2026-12-01 10:00:00', '{}'),"
        " ('o', 'ns', 'r2', 's-one', 'u1', 'active', 'second goal', '2026-12-02 09:00:00', NULL,"
        " '{\"off_record\": true}'),"
        " ('o', 'ns', 'r3', 'S-Two', 'u1', 'completed', 'third goal', '2026-12-02 09:00:00',"
        " '2026-12-02 11:00:00', '{}')",
    )
    # One line per lineage, session as stored, repository and branch, those of the newest
    # rows first.
    lines = await store.scoped_lines("o", "ns", WHOLE_NAMESPACE, ch=ch)
    assert [(ln.lineage, ln.session, ln.is_session) for ln in lines] == [
        ("s-three", "s-three", False),
        ("s-one", "S-Two", True),
        ("s-one", "S-One", True),
    ]
    u2 = ReadFilters(scope="own_user", user_id="u2", session_id=None)
    assert [ln.session for ln in await store.scoped_lines("o", "ns", u2, ch=ch)] == ["s-three"]
    # A run is found under the id its session's rows store (`S-Two`) or lowercased
    # (`s-one`), and keyed lowercased.
    runs = await store.session_runs(
        "o", "ns", {"s-one": ["S-One"], "s-two": ["S-Two"], "s-none": []}, WHOLE_NAMESPACE, ch=ch
    )
    assert runs == {
        "s-one": store.SessionRuns(
            active=1,
            last_at=datetime(2026, 12, 2, 9, 0),
            goal="second goal",
            run_user="u1",
            off_record=True,
        ),
        "s-two": store.SessionRuns(
            active=0,
            last_at=datetime(2026, 12, 2, 11, 0),
            goal="third goal",
            run_user="u1",
            off_record=False,
        ),
    }
    own = await store.own_scoped_rows("o", "ns", ["agent:x"], REPO, WHOLE_NAMESPACE, ch=ch)
    assert own == []
    actors = ["agent:x", "agent:y"]
    own = await store.own_scoped_rows("o", "ns", actors, "", WHOLE_NAMESPACE, ch=ch)
    assert [(r.memory_key, r.session, r.lineage) for r in own] == [
        ("c", "s-three", "s-three"),
        ("b", "S-Two", "s-one"),
        ("a", "S-One", "s-one"),
    ]
    own = await store.own_scoped_rows("o", "ns", actors, "", u2, ch=ch)
    assert [r.memory_key for r in own] == ["c"]


# The runs read of a request that reads the whole namespace, as it is sent.
_WHOLE_RUNS_SQL = """
    SELECT lower(session_id) AS sid, countIf(status = 'active') AS active,
           max(coalesce(completed_at, started_at)) AS last_at,
           argMax(substringUTF8(goal, 1, 120), started_at) AS goal,
           argMax(user_id, started_at) AS run_user,
           argMax(JSONExtractBool(metadata, 'off_record'), started_at) AS off_record
    FROM loom.agent_runs FINAL
    WHERE org = {org:String} AND namespace = {ns:String}
      AND session_id IN {sids:Array(String)}
    GROUP BY sid
    LIMIT 1000
"""
_U1 = ReadFilters(scope="own_user", user_id="u1", session_id=None)
_WEEK = NOW - timedelta(days=7)


def _session_row(key: str, session: str = "s-1", lineage: str = "") -> dict[str, Any]:
    """A session row as both rows reads of the module answer it."""
    tags = ["scope:session", *([f"lineage:{lineage}"] if lineage else [])]
    return {
        "memory_key": key,
        "session_id": session,
        "lineage": lineage or session,
        "tags": tags,
        "created_at": NOW - timedelta(days=3),
        "repo_tag": "",
        "branch_tag": "",
        "is_session": True,
    }


def _entry(row: dict[str, Any]) -> _MemoryListEntry:
    return _MemoryListEntry(
        memory_key=row["memory_key"],
        memory_type="semantic",
        confidence=1.0,
        version=1,
        created_at=row["created_at"],
        tags=row["tags"],
        session_id=row["session_id"],
    )


Caller = tuple[AuthInfo | None, ReadFilters | None]


def _pinned(user: str) -> Caller:
    """A caller whose token is pinned to `user`: the token alone resolves its scope."""
    return principal("writer", read_user_id=user), None


def _whole() -> Caller:
    return principal("writer"), None


@contextmanager
def _as(caller: Caller) -> Iterator[None]:
    """The request of `caller`: a principal (None with auth off) and the read scope the
    transport bound for it, None when the token alone decides."""
    auth, bound = caller
    with acting_as(auth):
        if bound is None:
            yield
        else:
            with read_filters_bound(auth, bound):
                yield


async def _answers(
    world: World,
    caller: Caller,
    key: str = "plan",
    session: str = "s-1",
    lineage: str = "",
) -> tuple[tuple[int, list[str]] | None, tuple[list[str], list[Any]], tuple[bool, str], bool]:
    """What `caller` reads of the session row `key`, each reader asked with nothing
    remembered: the weekly count and its keys, `applies="ended"`'s lineages and merges, a
    search hit's mark and label, a list entry's mark."""
    row = _session_row(key, session, lineage)
    world.memory = [row]
    hit, entry = _hit(key, row["tags"], session), _entry(row)
    with _as(caller):
        ttl_cache.clear_all()
        counted = await scope_ended.scoped_ended("o", "ns", _WEEK)
        ttl_cache.clear_all()
        listed = await scope_ended.ended_filter("o", "ns")
        ttl_cache.clear_all()
        await _mark([hit])
        ttl_cache.clear_all()
        await _mark([entry], op="memory.list")
    ttl_cache.clear_all()
    return (
        (counted.count, counted.keys) if counted is not None else None,
        listed,
        (hit.fact_scope_ended, hit.fact_scope_label),
        entry.fact_scope_ended,
    )


_ENDED = ((1, ["plan"]), (["s-1"], []), (True, "(session ended)"), True)


async def test_the_runs_read_carries_the_read_scope(world: World) -> None:
    """The runs read is bounded by the read scope it is handed: under `own_user` to the
    scope's user, under `own_session` to that user's runs in the scope's session. A scope
    that reads the whole namespace sends the statement with no scope predicate and binds
    `org`, `ns` and `sids` alone, also when it names a user and a session."""
    sessions = {"s-1": ["s-1"]}
    await store.session_runs("o", "ns", sessions, _U1)
    own_session = ReadFilters(scope="own_session", user_id="u1", session_id="s-1")
    await store.session_runs("o", "ns", sessions, own_session)
    await store.session_runs("o", "ns", sessions, WHOLE_NAMESPACE)
    named = ReadFilters(scope="namespace", user_id="u1", session_id="s-1")
    await store.session_runs("o", "ns", sessions, named)
    user, session, whole, body = world.ch.statements("FROM loom.agent_runs")

    assert user.sql == _WHOLE_RUNS_SQL.replace(
        "{sids:Array(String)}\n", "{sids:Array(String)} AND user_id = {scope_uid:String}\n"
    )
    assert user.params == {"org": "o", "ns": "ns", "sids": ["s-1"], "scope_uid": "u1"}
    assert session.sql == _WHOLE_RUNS_SQL.replace(
        "{sids:Array(String)}\n",
        "{sids:Array(String)} AND user_id = {scope_uid:String}"
        " AND session_id = {scope_sid:String}\n",
    )
    assert session.params == user.params | {"scope_sid": "s-1"}
    for read in (whole, body):
        assert read.sql == _WHOLE_RUNS_SQL
        assert read.params == {"org": "o", "ns": "ns", "sids": ["s-1"]}


@pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse binary not installed")
async def test_the_runs_read_keeps_to_the_read_scope_on_the_production_table() -> None:
    """On loom.agent_runs as schema.sql defines it, with two users' runs under one session
    id: the whole namespace reads every run of the id, a scope narrowed to one user that
    user's runs, `own_session` those of its session alone, and a user with none reads
    none."""
    ch = LocalCH(
        ddl("agent_runs"),
        "INSERT INTO loom.agent_runs (org, namespace, run_id, session_id, user_id, status, goal,"
        " started_at, completed_at, metadata) VALUES"
        " ('o', 'ns', 'r1', 's-1', 'u1', 'completed', 'goal of u1', '2026-12-09 09:00:00',"
        " '2026-12-09 10:00:00', '{}'),"
        " ('o', 'ns', 'r2', 's-1', 'u2', 'active', 'goal of u2', '2026-12-12 11:00:00', NULL,"
        " '{}'),"
        " ('o', 'ns', 'r3', 's-2', 'u1', 'completed', 'later goal', '2026-12-10 09:00:00',"
        " '2026-12-10 10:00:00', '{}')",
    )
    sessions = {"s-1": ["s-1"], "s-2": ["s-2"]}

    async def read(scope: ReadFilters) -> dict[str, store.SessionRuns]:
        return await store.session_runs("o", "ns", sessions, scope, ch=ch)

    def runs(active: int, last_at: datetime, goal: str, user: str) -> store.SessionRuns:
        return store.SessionRuns(
            active=active, last_at=last_at, goal=goal, run_user=user, off_record=False
        )

    first = runs(0, datetime(2026, 12, 9, 10, 0), "goal of u1", "u1")
    open_ = runs(1, datetime(2026, 12, 12, 11, 0), "goal of u2", "u2")
    later = runs(0, datetime(2026, 12, 10, 10, 0), "later goal", "u1")
    assert await read(WHOLE_NAMESPACE) == {"s-1": open_, "s-2": later}
    assert await read(_U1) == {"s-1": first, "s-2": later}
    u2 = ReadFilters(scope="own_user", user_id="u2", session_id=None)
    assert await read(u2) == {"s-1": open_}
    assert await read(ReadFilters(scope="own_session", user_id="u1", session_id="s-2")) == {
        "s-2": later
    }
    assert await read(ReadFilters(scope="own_user", user_id="u3", session_id=None)) == {}


def _narrowed_to_u1() -> list[Caller]:
    """The three requests narrowed to `u1`: a pinned token, a token with the `own_session`
    claim whose request names the user and the session, and a namespace-wide token whose
    request narrows itself."""
    return [
        _pinned("u1"),
        (
            principal("writer", read_scope="own_session"),
            ReadFilters(scope="own_session", user_id="u1", session_id="s-1"),
        ),
        (principal("writer"), _U1),
    ]


@pytest.mark.parametrize("form", range(3), ids=["pinned", "own_session", "request_own_user"])
@pytest.mark.parametrize(
    "other",
    [[_run(1, active=1, run_user="u2")], [_run(4, run_user="u2")], []],
    ids=["other_open", "other_recent", "no_other"],
)
async def test_a_narrowed_request_is_told_a_sessions_end_from_its_own_runs(
    world: World, monkeypatch: pytest.MonkeyPatch, form: int, other: list[dict[str, Any]]
) -> None:
    """A request narrowed to one user reads its session's memories as ended once that
    user's runs under the session id closed and idled, whatever state another user's run
    under the same id is in: the weekly count, `applies="ended"`, a search hit and a list
    entry all say so."""
    monkeypatch.setattr(scope_ended, "session_owner", lambda: "human:dana@example.com")
    world.runs["s-1"] = [_run(48, run_user="u1"), *other]
    assert await _answers(world, _narrowed_to_u1()[form]) == _ENDED


async def test_a_session_with_no_run_inside_the_scope_has_not_ended(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A lineage with no run inside the read scope has not ended: a request narrowed to a
    user who holds a session memory and no run under its session id reads no end."""
    monkeypatch.setattr(scope_ended, "session_owner", lambda: "human:dana@example.com")
    world.runs["s-1"] = [_run(48, run_user="u1")]
    assert await _answers(world, _pinned("u2"), key="notes") == (
        (0, []),
        ([], []),
        (False, ""),
        False,
    )


async def test_the_label_names_the_goal_of_a_run_inside_the_scope(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The label of a session memory that has not ended names the goal of the newest run
    inside the read scope. A run outside it lends no goal."""
    monkeypatch.setattr(scope_ended, "session_owner", lambda: "human:dana@example.com")
    theirs = _run(1, active=1, run_user="u2", goal="goal of u2")
    world.runs["s-1"] = [_run(48, run_user="u1", goal="goal of u1"), theirs]
    *_, (ended, label), _ = await _answers(world, _pinned("u2"), key="notes")
    assert (ended, label) == (False, '(applies to: session of 1 Dec, "goal of u2")')
    *_, (_, label), _ = await _answers(world, _pinned("u1"))
    assert "goal of u2" not in label

    # The newest run inside the scope is named, also when a run outside it is newer.
    world.runs["s-1"] = [_run(2, active=1, run_user="u1", goal="goal of u1"), theirs]
    *_, (ended, label), _ = await _answers(world, _pinned("u1"))
    assert (ended, label) == (False, '(applies to: session of 1 Dec, "goal of u1")')

    # A run of another user handed to the label lends no goal either.
    held = [("s-1", store.SessionRuns(**theirs))]
    monkeypatch.setattr(scope_ended, "request_scope", lambda: _U1)
    assert scope_ended._goal(held, "s-1", "s-1") == ""
    u2 = ReadFilters(scope="own_user", user_id="u2", session_id=None)
    monkeypatch.setattr(scope_ended, "request_scope", lambda: u2)
    assert scope_ended._goal(held, "s-1", "s-1") == "goal of u2"


async def test_the_runs_cache_holds_no_answer_across_scopes(world: World) -> None:
    """The runs read is remembered per read scope: a request is never handed the runs
    read for another scope, requests of one scope share one read, and requests that read
    the whole namespace share one whatever user or session their bodies name. A scope
    narrowed to a user and one narrowed to that user's session are two scopes."""
    world.runs["s-1"] = [
        _run(48, run_user="u1", goal="goal of u1"),
        _run(1, active=1, run_user="u2", goal="goal of u2"),
    ]
    theirs = (False, '(applies to: session of 1 Dec, "goal of u2")')
    mine = (True, "(session ended)")
    own_session = ReadFilters(scope="own_session", user_id="u1", session_id="s-1")
    named = ReadFilters(scope="namespace", user_id="u1", session_id="s-1")
    callers = [
        (_pinned("u2"), theirs),
        (_pinned("u1"), mine),
        (_pinned("u1"), mine),
        ((principal("writer", read_scope="own_session"), own_session), mine),
        (_whole(), theirs),
        ((principal("writer"), named), theirs),
    ]

    async def asked(order: list[tuple[Caller, tuple[bool, str]]]) -> list[int]:
        ttl_cache.clear_all()
        before = len(world.ch.statements("FROM loom.agent_runs"))
        sent = []
        for caller, answer in order:
            hit = _hit("plan", ["scope:session"], "s-1")
            with _as(caller):
                await _mark([hit])
            assert (hit.fact_scope_ended, hit.fact_scope_label) == answer
            sent.append(len(world.ch.statements("FROM loom.agent_runs")) - before)
        return sent

    assert await asked(callers) == [1, 2, 2, 3, 4, 4]
    assert await asked(callers[::-1]) == [1, 1, 2, 3, 3, 4]


@pytest.mark.parametrize("signed_in", [True, False], ids=["namespace_token", "auth_off"])
async def test_the_whole_namespace_reads_every_run_of_a_session_id(
    world: World, monkeypatch: pytest.MonkeyPatch, signed_in: bool
) -> None:
    """A request that reads the whole namespace judges a session id as one lineage,
    whoever's runs it holds: not ended while any run under it is open or recent, ended
    once all closed and idled. Its runs statement carries no scope predicate."""
    monkeypatch.setattr(scope_ended, "session_owner", lambda: "human:dana@example.com")
    caller: Caller = _whole() if signed_in else (None, None)
    mine = _run(48, run_user="u1", goal="goal of u1")
    not_ended = ((0, []), ([], []), (False, '(applies to: session of 1 Dec, "goal of u2")'), False)
    for theirs in (
        _run(1, active=1, run_user="u2", goal="goal of u2"),
        _run(4, run_user="u2", goal="goal of u2"),
    ):
        world.runs["s-1"] = [mine, theirs]
        assert await _answers(world, caller) == not_ended
    world.runs["s-1"] = [mine, _run(30, run_user="u2")]
    assert await _answers(world, caller) == _ENDED
    # One runs read for each of the four readers in each of the three worlds.
    reads = world.ch.statements("FROM loom.agent_runs")
    assert len(reads) == 12 and {r.sql for r in reads} == {_WHOLE_RUNS_SQL}
    assert all(r.params == {"org": "o", "ns": "ns", "sids": ["s-1"]} for r in reads)


async def test_an_unresolved_scope_reads_no_run(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under a read scope that does not resolve no runs statement is sent: nothing is
    marked, listed or counted as ended, and each answer is noted as partial."""
    monkeypatch.setattr(scope_ended, "session_owner", lambda: "human:dana@example.com")
    world.runs["s-1"] = _run(48)
    world.memory = [_session_row("plan")]
    hit = _hit("plan", ["scope:session"], "s-1")
    with _as((principal("writer", read_scope="own_user"), None)), degradations.unit():
        await _mark([hit])
        assert await scope_ended.ended_filter("o", "ns") == ([], [])
        assert await scope_ended.scoped_ended("o", "ns", _WEEK) is None
        notes = degradations.current()
    assert [note.split(" (")[0] for note in notes] == [
        "memory.search: fact_scope_unverified",
        "memory.list: fact_scope_unverified",
        "context.pack: fact_scope_unverified",
    ]
    assert all("IDENTITY_INCOMPLETE" in note for note in notes)
    assert (hit.fact_scope_ended, hit.fact_scope_label) == (False, "")
    assert not world.ch.statements("FROM loom.agent_runs")


async def test_under_own_session_a_lineage_ends_with_its_own_session(
    world: World, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under `own_session` a lineage is judged by the scope's session alone: a memory of a
    later session of the lineage ends once the scope's user's runs in that session closed
    and idled, also while a run of the lineage's first session is open. Under `own_user`
    and for the whole namespace every session of the lineage counts. A memory of the
    scope's session whose lineage's runs are all in another session has not ended under
    `own_session`, and has under `own_user` once those runs closed and idled."""
    monkeypatch.setattr(scope_ended, "session_owner", lambda: "human:dana@example.com")
    world.runs["s-1"] = _run(1, active=1)
    world.runs["s-2"] = _run(48)
    own_session: Caller = (
        principal("writer", read_scope="own_session"),
        ReadFilters(scope="own_session", user_id="u1", session_id="s-2"),
    )

    async def later(caller: Caller) -> Any:
        return await _answers(world, caller, key="later", session="s-2", lineage="s-1")

    ended = ((1, ["later"]), (["s-1"], []), (True, "(session ended)"), True)
    assert await later(own_session) == ended
    for caller in (_pinned("u1"), _whole()):
        answers = await later(caller)
        assert answers[:2] == ((0, []), ([], []))
        assert (answers[2][0], answers[3]) == (False, False)

    # Only the lineage's first session holds a run, closed and idle.
    world.runs = {"s-1": _run(48)}
    assert await later(own_session) == ((0, []), ([], []), (False, ""), False)
    assert await later(_pinned("u1")) == ended
