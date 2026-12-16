"""`run_links.record`: what a run's report of commits and a pull request writes, against
the run's stored links. A sha is written once; a PR number writes one marker and links the
run's pending commits on its branch that no other PR the run named can hold; a PR merged
before a commit does not take it, as far as the writer may read the PR history; moved and
replaced rows keep the first recorded_at."""

from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta
from typing import Any

import pytest

from server.code.app import run_links
from server.code.domain.run_links import CommitRef, RunRef
from server.code.store import index as code_index
from server.core.ch import sequential_reads_active
from server.operations.base import Role
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

OLD = datetime(2030, 1, 31, 23, 0, 0)
MERGED = datetime(2029, 12, 1, 8, 0, 0)
BEFORE, AFTER = MERGED - timedelta(hours=1), MERGED + timedelta(hours=1)
A, B, C = "a" * 40, "b" * 40, "c" * 40

RUN = RunRef(
    org="o",
    namespace="ns",
    run_id="r1",
    agent="claude",
    user_id="-",
    session_id="s1",
    actor="human:ana@x.io",
    client="claude-code",
    presence="on",
    repo_id="abc1234567",
    repo_name="acme/widgets",
    branch="feat/x",
)


def _stored(sha: str, *, pr: int = 0, state: str = "pending", **over: Any) -> dict[str, Any]:
    return {
        "pr_number": pr,
        "sha": sha,
        "state": state,
        "branch": "feat/x",
        "subject": "",
        "committed_at": None,
        "source": "",
        "merged": False,
        "merge_sha": "",
        "merged_at": None,
        "recorded_at": OLD,
        **over,
    }


def _ch(monkeypatch: pytest.MonkeyPatch, stored: list[dict[str, Any]]) -> RecordingCH:
    consistent: list[bool] = []

    def answer(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        consistent.append(sequential_reads_active())
        return stored

    ch = RecordingCH().on("FROM loom.code_run_links FINAL", answer)
    ch.consistent = consistent  # type: ignore[attr-defined]
    return ch.install(monkeypatch, "server.code.app.run_links")


def _commit(sha: str, branch: str = "", subject: str = "") -> CommitRef:
    return CommitRef(sha=sha, branch=branch, subject=subject, committed_at=None)


def _made(sha: str, at: datetime) -> CommitRef:
    return CommitRef(sha=sha, branch="", subject="", committed_at=at)


def _ledger(
    monkeypatch: pytest.MonkeyPatch,
    *,
    fail: bool = False,
    readable: bool | None | Exception = True,
) -> list[list[int]]:
    """The repository's PR history, kept: PR 42 merged at MERGED, in a code namespace the
    writer reads when `readable` (None: the grant could not be verified; an exception: the
    check failed). Answers the PR numbers each read asked for."""
    from server.code.app.repo_scope import Repository

    asked: list[list[int]] = []

    class Ledger:
        def __init__(self, *_: Any) -> None:
            pass

        async def pr_merges(
            self, org: str, ns: str, *, prs: Any, shas: Any
        ) -> list[dict[str, Any]]:
            asked.append(list(prs))
            if fail:
                raise RuntimeError("ledger down")
            return [{"pr_number": 42, "merge_commit_sha": C, "merged_at": MERGED}]

    async def reach(org: str, ns: str, role: Role) -> bool | None:
        assert (ns, role) == ("code-acme", Role.VIEWER)
        if isinstance(readable, Exception):
            raise readable
        return readable

    repos = {RUN.repo_id: Repository(RUN.repo_id, "acme/widgets", "code-acme")}
    monkeypatch.setattr(settings, "code_pr_history_enabled", True)
    monkeypatch.setattr(run_links, "repositories_by_id", lambda org: repos)
    monkeypatch.setattr(run_links, "trunk_namespace_of", lambda org, ns: ns)
    monkeypatch.setattr(run_links, "row_reach", reach)
    monkeypatch.setattr(code_index, "CodeRepo", Ledger)
    return asked


def _keys(rows: list[dict[str, Any]]) -> list[tuple[int, str, str, str]]:
    return [(r["pr_number"], r["sha"], r["state"], r["source"]) for r in rows]


@pytest.mark.asyncio
async def test_each_new_sha_is_pending_and_its_run_is_copied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _ch(monkeypatch, [])
    n = await run_links.record(RUN, [_commit(A, subject="Add x"), _commit(A), _commit(B)], None)
    rows = ch.inserted("code_run_links")
    assert n == 2
    assert _keys(rows) == [(0, A, "pending", ""), (0, B, "pending", "")]
    first = rows[0]
    assert (first["actor"], first["client"], first["presence"]) == (
        "human:ana@x.io",
        "claude-code",
        "on",
    )
    assert (first["branch"], first["subject"], first["session_id"]) == ("feat/x", "Add x", "s1")
    assert ch.consistent == [True]  # type: ignore[attr-defined]


@pytest.mark.asyncio
async def test_the_link_set_read_asks_for_the_calls_shas_and_for_pending_only_with_a_pr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run's links have no bound: the read takes the rows `record` needs, never the
    whole set, so a run past the read's limit cannot hide a held sha."""
    ch = _ch(monkeypatch, [])
    await run_links.record(RUN, [_commit(B), _commit(A)], None)
    await run_links.record(RUN, [], 5)
    first, second = ch.statements("FROM loom.code_run_links FINAL")
    assert (first.params["shas"], first.params["pending"]) == ([A, B], False)
    assert (second.params["shas"], second.params["pending"]) == ([], True)


@pytest.mark.asyncio
async def test_a_held_sha_in_any_state_is_not_written_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored = [_stored(A), _stored(B, pr=7, state="linked", source="branch")]
    ch = _ch(monkeypatch, stored)
    assert await run_links.record(RUN, [_commit(A), _commit(B), _commit(C)], None) == 1
    assert _keys(ch.inserted("code_run_links")) == [(0, C, "pending", "")]


@pytest.mark.asyncio
async def test_a_pr_number_writes_its_marker_and_moves_the_branchs_pending_commits(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored = [_stored(A, subject="kept"), _stored(B, branch="other")]
    ch = _ch(monkeypatch, stored)
    assert await run_links.record(RUN, [], 42) == 0
    rows = ch.inserted("code_run_links")
    assert _keys(rows) == [
        (42, "", "linked", "explicit"),
        (42, A, "linked", "explicit"),
        (0, A, "moved", ""),
    ]
    marker, linked, moved = rows
    assert marker["branch"] == "feat/x" and marker["recorded_at"] != OLD
    assert linked["recorded_at"] == moved["recorded_at"] == OLD
    assert linked["subject"] == "kept"
    assert linked["version"] == moved["version"]


@pytest.mark.asyncio
async def test_a_replayed_pr_number_writes_no_second_marker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored = [_stored("", pr=42, state="linked", source="explicit")]
    ch = _ch(monkeypatch, stored)
    await run_links.record(RUN, [], 42)
    assert ch.inserted("code_run_links") == []


@pytest.mark.asyncio
async def test_an_explicit_marker_over_a_trailer_marker_keeps_its_partition(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    trailer = _stored(
        "",
        pr=42,
        state="linked",
        source="trailer",
        recorded_at=MERGED,
        merged=True,
        merge_sha=C,
        merged_at=MERGED,
    )
    ch = _ch(monkeypatch, [trailer])
    await run_links.record(RUN, [], 42)
    (marker,) = ch.inserted("code_run_links")
    assert (marker["source"], marker["recorded_at"], marker["actor"]) == (
        "explicit",
        MERGED,
        "human:ana@x.io",
    )
    assert (marker["merged"], marker["merge_sha"]) == (True, C)


@pytest.mark.asyncio
async def test_a_commit_after_the_marker_links_straight_to_the_pr(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stored = [_stored("", pr=42, state="linked", source="explicit")]
    ch = _ch(monkeypatch, stored)
    assert await run_links.record(RUN, [_commit(A), _commit(B, branch="elsewhere")], None) == 2
    assert _keys(ch.inserted("code_run_links")) == [
        (42, A, "linked", "explicit"),
        (0, B, "pending", ""),
    ]


@pytest.mark.asyncio
async def test_commits_and_their_pr_in_one_call_link_at_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _ch(monkeypatch, [])
    await run_links.record(RUN, [_commit(A)], 9)
    assert _keys(ch.inserted("code_run_links")) == [
        (9, A, "linked", "explicit"),
        (9, "", "linked", "explicit"),
    ]


@pytest.mark.asyncio
async def test_a_run_with_no_repository_records_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _ch(monkeypatch, [])
    run = replace(RUN, repo_id="")
    assert await run_links.record(run, [_commit(A)], 3) == 0
    assert ch.calls == []


@pytest.mark.asyncio
@pytest.mark.parametrize("branch", ["feat/x", ""])
async def test_a_named_pr_merged_before_a_commit_does_not_take_it(
    monkeypatch: pytest.MonkeyPatch, branch: str
) -> None:
    """The run named #42, #42 squash merged, and the run went on committing on a branch
    re-created with the same name, or named #42 with no branch known: the later commit
    waits for the resolver, the one made before the merge links to #42."""
    asked = _ledger(monkeypatch)
    ch = _ch(monkeypatch, [_stored("", pr=42, state="linked", source="explicit", branch=branch)])
    assert await run_links.record(RUN, [_made(A, BEFORE), _made(B, AFTER)], None) == 2
    assert _keys(ch.inserted("code_run_links")) == [
        (42, A, "linked", "explicit"),
        (0, B, "pending", ""),
    ]
    assert asked == [[42]]


@pytest.mark.asyncio
async def test_a_marker_that_recorded_its_merge_bounds_commits_for_a_reader_of_the_index(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#43's explicit marker kept the merge of the trailer marker it replaced, and the PR
    history lacks #43."""
    asked = _ledger(monkeypatch)
    marker = _stored("", pr=43, state="linked", source="explicit", merged=True, merged_at=MERGED)
    ch = _ch(monkeypatch, [marker])
    await run_links.record(RUN, [_made(A, BEFORE), _made(B, AFTER)], None)
    assert _keys(ch.inserted("code_run_links")) == [
        (43, A, "linked", "explicit"),
        (0, B, "pending", ""),
    ]
    assert asked == [[43]]


@pytest.mark.asyncio
@pytest.mark.parametrize("why", ["unreadable", "no_pr_history"])
async def test_a_writer_who_cannot_read_the_pr_history_links_by_the_runs_word_alone(
    monkeypatch: pytest.MonkeyPatch, why: str
) -> None:
    """No merge decides which commits a named PR takes when the writer may not read the
    repository's code namespace, or when no PR history is kept: what `run.get` shows of
    the links would tell the writer when the PR merged."""
    asked = _ledger(monkeypatch, readable=why != "unreadable")
    if why == "no_pr_history":
        monkeypatch.setattr(settings, "code_pr_history_enabled", False)
    marker = _stored("", pr=42, state="linked", source="explicit", merged=True, merged_at=MERGED)
    ch = _ch(monkeypatch, [marker])
    await run_links.record(RUN, [_made(A, BEFORE), _made(B, AFTER)], None)
    assert _keys(ch.inserted("code_run_links")) == [
        (42, A, "linked", "explicit"),
        (42, B, "linked", "explicit"),
    ]
    assert asked == []


@pytest.mark.asyncio
async def test_a_pr_number_moves_only_the_pending_commits_made_before_its_merge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _ledger(monkeypatch)
    ch = _ch(monkeypatch, [_stored(A, committed_at=BEFORE), _stored(B, committed_at=AFTER)])
    await run_links.record(RUN, [], 42)
    assert _keys(ch.inserted("code_run_links")) == [
        (42, "", "linked", "explicit"),
        (42, A, "linked", "explicit"),
        (0, A, "moved", ""),
    ]


@pytest.mark.asyncio
async def test_a_pending_commit_two_named_prs_can_hold_stays_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run named #42, then #43 on a branch re-created with the same name: a commit made
    before #42 merged can be either's and waits for the resolver, as a new commit would;
    one made after it moves to #43."""
    _ledger(monkeypatch)
    marker = _stored("", pr=42, state="linked", source="explicit")
    pending = [_stored(A, committed_at=BEFORE), _stored(B, committed_at=AFTER)]
    ch = _ch(monkeypatch, [marker, *pending])
    await run_links.record(RUN, [], 43)
    assert _keys(ch.inserted("code_run_links")) == [
        (43, "", "linked", "explicit"),
        (43, B, "linked", "explicit"),
        (0, B, "moved", ""),
    ]


@pytest.mark.asyncio
async def test_a_replayed_pr_number_moves_no_commit_another_named_pr_can_hold(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    markers = [_stored("", pr=n, state="linked", source="explicit") for n in (8, 9)]
    ch = _ch(monkeypatch, [*markers, _stored(A)])
    await run_links.record(RUN, [], 9)
    assert ch.inserted("code_run_links") == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fail", "readable"), [(True, True), (False, None), (False, RuntimeError("grants down"))]
)
async def test_an_unread_pr_history_leaves_the_commits_to_the_resolver(
    monkeypatch: pytest.MonkeyPatch, fail: bool, readable: bool | None | Exception
) -> None:
    """The PR history read failed, or the writer's grant on the code namespace could not
    be verified or checked, which is no refusal: the commits wait for the resolver rather
    than link by the run's word alone, which would take a commit made after the PR merged."""
    asked = _ledger(monkeypatch, fail=fail, readable=readable)
    noted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        run_links.degradations, "partial", lambda p, effect, reason="": noted.append((p, effect))
    )
    ch = _ch(monkeypatch, [_stored(B)])
    assert await run_links.record(RUN, [_made(A, BEFORE)], 42) == 1
    assert _keys(ch.inserted("code_run_links")) == [
        (0, A, "pending", ""),
        (42, "", "linked", "explicit"),
    ]
    assert noted == [("run_links", "merges_unread")]
    assert asked == ([[42]] if fail else [])


@pytest.mark.asyncio
async def test_the_pr_history_is_read_only_for_a_pr_the_run_named(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _ledger(monkeypatch)
    ch = _ch(monkeypatch, [_stored(B, pr=7, state="linked", source="branch")])
    await run_links.record(RUN, [_commit(A), _commit(B)], None)
    await run_links.record(RUN, [_commit(B)], None)
    assert _keys(ch.inserted("code_run_links")) == [(0, A, "pending", "")]
    assert asked == []
