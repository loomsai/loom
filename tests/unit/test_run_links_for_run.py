"""`run_links.for_run`, what `run.get` shows of a run's commits and pull requests: one
entry a sha and a PR of a repository, merge facts from the PR history, only what the run
recorded itself for a caller who cannot read the repository's code namespace, and why
each pending commit is pending."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

from server.code.app import run_links
from server.code.domain.index.repos import RegistryUnread
from server.code.store import index as code_index
from server.settings import settings
from tests.unit.ch_fake import RecordingCH

T0 = datetime(2030, 3, 1, 12, 0, 0)
MERGED = datetime(2030, 3, 2, 8, 0, 0)
RESOLVED = datetime(2030, 3, 2, 9, 0, 0)
A, B, C, D, M = "a" * 40, "b" * 40, "c" * 40, "d" * 40, "e" * 40
REPO, OTHER = "abc1234567", "fed7654321"


def _link(pr: int, sha: str, state: str, source: str = "", **over: Any) -> dict[str, Any]:
    return {
        "repo_id": REPO,
        "pr_number": pr,
        "sha": sha,
        "branch": "feat/x",
        "subject": "",
        "committed_at": None,
        "state": state,
        "source": source,
        "merged": False,
        "merge_sha": "",
        "merged_at": None,
        "recorded_at": T0,
        "resolved_at": None,
        **over,
    }


# What the resolver decided carries `resolved_at`; a trailer marker comes from a PR body.
LINKS = [
    _link(0, A, "pending", subject="Add a"),
    _link(7, B, "linked", "branch", resolved_at=RESOLVED, merged=True, merge_sha=M),
    _link(7, "", "linked", "trailer", merged=True, merge_sha=C, merged_at=T0),
    _link(0, C, "direct", "direct", resolved_at=RESOLVED),
]


class _Ledger:
    asked: list[tuple[str, list[int]]] = []

    def __init__(self, *_: Any) -> None:
        pass

    async def pr_merges(self, org: str, ns: str, *, prs: Any, shas: Any) -> list[dict[str, Any]]:
        """`acme/widgets` holds #7, merged; `acme/gadgets` has not synced its #7 yet."""
        _Ledger.asked.append((ns, list(prs)))
        if ns != "code-acme":
            return []
        return [{"pr_number": 7, "merge_commit_sha": M, "merged_at": MERGED}]


def _setup(
    monkeypatch: pytest.MonkeyPatch,
    *,
    enabled: bool = True,
    known: bool | None = True,
    readable: tuple[str, ...] = ("code-acme", "code-gadgets"),
    links: list[dict[str, Any]] = LINKS,
) -> RecordingCH:
    """`readable`: the code namespaces the caller reads."""
    from server.code.app.repo_scope import Repository

    monkeypatch.setattr(settings, "code_pr_history_enabled", enabled)

    def repositories(org: str) -> dict[str, Any]:
        if known is None:
            raise RegistryUnread("unread")
        return (
            {
                REPO: Repository(REPO, "acme/widgets", "code-acme"),
                OTHER: Repository(OTHER, "acme/gadgets", "code-gadgets"),
            }
            if known
            else {}
        )

    async def gate(org: str, ns: str) -> str:
        return ns if ns in readable else ""

    monkeypatch.setattr(run_links, "repositories_by_id", repositories)
    monkeypatch.setattr(run_links, "readable_repo_namespace", gate)
    monkeypatch.setattr(code_index, "CodeRepo", _Ledger)
    _Ledger.asked = []
    ch = RecordingCH().on("FROM loom.code_run_links FINAL", links)
    return ch.install(monkeypatch, "server.code.app.run_links")


@pytest.mark.asyncio
async def test_a_reader_of_the_code_index_gets_the_ledgers_merge_facts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _setup(monkeypatch)
    code = await run_links.for_run("o", "ns", "r1", REPO)
    assert [(c.sha, c.state, c.pr_number, c.source) for c in code.commits] == [
        (A, "pending", 0, ""),
        (B, "linked", 7, "branch"),
        (C, "direct", 0, "direct"),
    ]
    assert code.commits[0].subject == "Add a"
    (pr,) = code.prs
    assert (pr.repo_id, pr.pr_number, pr.source, pr.merged) == (REPO, 7, "trailer", True)
    assert pr.merge_sha == M
    assert pr.merged_at == "2030-03-02T08:00:00.000Z"
    assert code.commits[1].merged and code.commits[1].merged_at == pr.merged_at
    assert [(p.sha, p.cause) for p in code.pending] == [(A, "not_merged")]
    assert _Ledger.asked == [("code-acme", [7])]


@pytest.mark.asyncio
async def test_a_caller_who_cannot_read_the_index_gets_only_what_the_run_recorded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The resolver linked B to #7 by its branch and C as a direct push, and #7's body named
    the run: of a repository whose code namespace the caller cannot read, none of it shows.
    The run's own marker on #9 and the commit `record` linked to it stand, without the
    merge facts the marker kept."""
    own = [
        _link(9, "", "linked", "explicit", merged=True, merge_sha=M, merged_at=MERGED),
        _link(9, D, "linked", "explicit"),
    ]
    _setup(monkeypatch, readable=(), links=[*LINKS, *own])
    code = await run_links.for_run("o", "ns", "r1", REPO)
    assert [(c.sha, c.state, c.pr_number, c.source, c.merged) for c in code.commits] == [
        (A, "pending", 0, "", False),
        (B, "pending", 0, "", False),
        (C, "pending", 0, "", False),
        (D, "linked", 9, "explicit", False),
    ]
    assert [(p.pr_number, p.source, p.merged, p.merge_sha, p.merged_at) for p in code.prs] == [
        (9, "explicit", False, "", "")
    ]
    assert [(p.sha, p.cause) for p in code.pending] == [
        (A, "repo_not_indexed"),
        (B, "repo_not_indexed"),
        (C, "repo_not_indexed"),
    ]
    assert _Ledger.asked == []


@pytest.mark.asyncio
async def test_a_reader_of_the_code_index_gets_the_resolvers_links_with_no_pr_history(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The resolver's rows outlive the PR history setting: a reader of the code namespace
    still gets them, with the merge facts they recorded."""
    _setup(monkeypatch, enabled=False)
    code = await run_links.for_run("o", "ns", "r1", REPO)
    assert [(c.sha, c.state) for c in code.commits] == [
        (A, "pending"),
        (B, "linked"),
        (C, "direct"),
    ]
    (pr,) = code.prs
    assert (pr.merged, pr.merge_sha) == (True, M)
    assert [(p.sha, p.cause) for p in code.pending] == [(A, "pr_history_off")]
    assert _Ledger.asked == []


@pytest.mark.asyncio
async def test_two_repositories_prs_of_one_number_stay_apart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run with no live state left reads its links in every repository: #7 of another
    repository is its own PR, and its commit gets that PR's merge facts, not those of the
    run's repository's #7."""
    links = [
        _link(7, B, "linked", "branch", resolved_at=RESOLVED),
        _link(7, D, "linked", "branch", repo_id=OTHER, resolved_at=RESOLVED),
        _link(7, "", "linked", "trailer", repo_id=OTHER, merged=True, merged_at=T0),
    ]
    _setup(monkeypatch, links=links)
    code = await run_links.for_run("o", "ns", "r1", "")
    assert [(p.repo_id, p.pr_number, p.merged_at, p.merge_sha) for p in code.prs] == [
        (REPO, 7, "2030-03-02T08:00:00.000Z", M),
        (OTHER, 7, "2030-03-01T12:00:00.000Z", ""),
    ]
    assert [(c.repo_id, c.sha, c.pr_number, c.merged_at) for c in code.commits] == [
        (REPO, B, 7, "2030-03-02T08:00:00.000Z"),
        (OTHER, D, 7, "2030-03-01T12:00:00.000Z"),
    ]
    assert sorted(_Ledger.asked) == [("code-acme", [7]), ("code-gadgets", [7])]


@pytest.mark.asyncio
async def test_a_sha_pending_in_two_repositories_is_pending_in_each(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run with no live state left reported one sha in two repositories, and the caller
    reads only the first: each pending entry names its repository and its own cause."""
    links = [_link(0, A, "pending"), _link(0, A, "pending", repo_id=OTHER)]
    _setup(monkeypatch, readable=("code-acme",), links=links)
    code = await run_links.for_run("o", "ns", "r1", "")
    assert [(p.repo_id, p.sha, p.cause) for p in code.pending] == [
        (REPO, A, "not_merged"),
        (OTHER, A, "repo_not_indexed"),
    ]
    assert [(c.repo_id, c.sha) for c in code.commits] == [(REPO, A), (OTHER, A)]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("enabled", "known", "cause"),
    [
        (False, True, "pr_history_off"),
        (True, False, "repo_not_indexed"),
        (True, None, "repo_not_indexed"),
    ],
)
async def test_why_a_commit_is_pending(
    monkeypatch: pytest.MonkeyPatch, enabled: bool, known: Any, cause: str
) -> None:
    _setup(monkeypatch, enabled=enabled, known=known)
    code = await run_links.for_run("o", "ns", "r1", REPO)
    assert code.pending and {p.cause for p in code.pending} == {cause}
    assert _Ledger.asked == []


@pytest.mark.asyncio
async def test_a_run_with_no_repository_left_reads_every_repository(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _setup(monkeypatch)
    await run_links.for_run("o", "ns", "r1", "")
    (read,) = ch.statements("FROM loom.code_run_links")
    assert "repo_id = {repo_id:String}" not in read.sql
    assert "WHERE namespace = {ns:String} AND run_id = {rid:String}" in read.sql
