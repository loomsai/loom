"""code.catch_up: the merged pull requests that changed an area after the caller's
position, oldest first by module, each with its stored brief's headline, the runs the
caller reads linked to it, its decisions and its runs' checks. A read moves no position;
`remember` keeps the newest listed. An unreadable repository answers as an unknown one,
and an unreadable linked run as no link at all."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

import server.auth.authz as authz
from server.code.api.models_history import CodeCatchUpInput, CodeCatchUpOutput
from server.code.app import catch_up, repo_scope, run_links
from server.code.domain import catch_up as cu
from server.code.domain.index.remote import repo_tag
from server.code.domain.index.repos import RegistryUnread
from server.core.errors import ValidationError
from server.identity.domain.read_scope import (
    NARROW_REFUSED_OPS,
    NARROW_SAFE_OPS,
    SCOPED_OPS,
    honours_read_scope,
)
from server.memory.app.code_plane_reads import PER_PATH_ROWS, DecisionRows
from server.operations.base import Role
from server.operations.reach_manifest import STATIC_REACH
from server.operations.registry import OPERATIONS_BY_NAME
from server.tasks.api.models_run import LinkedRun
from server.tasks.app.linked_runs import LinkedViews
from server.tasks.domain.run_visibility import LINKED_PRESENCE_KEYS
from tests.unit.test_linked_runs import FREE_TEXT, Reads, _head

REAL_LINKED_RUNS = run_links.linked_runs

ORG, TRUNK = "acme", "code-acme"
REMOTE = "https://github.com/acme/api.git"
REPO_ID = repo_tag(REMOTE).removeprefix("repo:")
REPOSITORY = repo_scope.Repository(REPO_ID, "acme/api", TRUNK)
NOW = datetime(2026, 12, 15, 9, 0)
OLDEST = datetime(2025, 11, 3, 9, 30)
COMMIT = "c" * 40
CFG = SimpleNamespace(
    org=ORG,
    namespace=TRUNK,
    git_branch="main",
    git_remote=REMOTE,
    repo="acme/api",
    pr_source="github",
)


def _pr(number: int, at: datetime, *files: str, **extra: Any) -> dict[str, Any]:
    return {
        "pr_number": number,
        "title": f"Change {number}",
        "author": "alice",
        "merged_at": at,
        "scope_files": list(files or ("src/billing/rounding.py",)),
        **extra,
    }


class _Repo:
    def __init__(self) -> None:
        self.prs: list[dict[str, Any]] = []
        self.asked: list[dict[str, Any]] = []
        self.briefs: dict[int, dict[str, Any]] = {}
        self.brief_reads: list[list[int]] = []
        self.brief_error: Exception | None = None
        self.horizon: dict[str, Any] | None = {"merge_sha": "a" * 40, "merged_at": OLDEST}

    async def prs_merged_after(self, org: str, ns: str, **kw: Any) -> list[dict[str, Any]]:
        self.asked.append({"org": org, "ns": ns, **kw})
        after = (kw["since_at"], kw["since_pr"])
        rows = [p for p in self.prs if (p["merged_at"], p["pr_number"]) > after]
        if kw["until_at"] is not None:
            rows = [p for p in rows if p["merged_at"] <= kw["until_at"]]
        rows.sort(key=lambda p: (p["merged_at"], p["pr_number"]))
        return rows[: kw["limit"]]

    async def review_brief_heads(self, org: str, ns: str, prs: Any) -> dict[int, dict[str, Any]]:
        self.brief_reads.append(list(prs))
        if self.brief_error:
            raise self.brief_error
        return {n: self.briefs[n] for n in prs if n in self.briefs}

    async def ledger_horizon_row(self, org: str, ns: str, *, branch: str) -> Any:
        return self.horizon


def _run(**kw: Any) -> dict[str, Any]:
    full = {
        "run_id": "run-1",
        "namespace": "team-a",
        "pr_number": 812,
        "agent": "claude-code",
        "started_by": "human:bob",
        "started_at": "2026-12-01T10:00:00.000Z",
        "outcome": "completed",
        "link_source": "trailer",
        "goal": "Fix the rounding of totals",
        "checks": [
            {"name": "pytest", "latest": "pass", "streak": 2},
            {"name": "lint", "latest": "fail", "streak": 1},
        ],
        "decisions": [
            {
                "memory_key": "decision:rounding",
                "namespace": "team-a",
                "scenario": "how to round",
                "outcome": "half to even",
            }
        ],
    }
    return LinkedRun.model_validate({**full, **kw}).model_dump(mode="json")


def _decision(key: str, *found_on: str, tags: tuple[str, ...] = ()) -> dict[str, Any]:
    return {
        "memory_key": key,
        "line": f"the rule {key}",
        "tags": list(tags),
        "found_on": list(found_on),
    }


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    repo = _Repo()
    state = SimpleNamespace(
        repo=repo,
        reach={TRUNK: True},
        known=True,
        registry_unread=False,
        views=LinkedViews({}, 0, ()),
        link_calls=[],
        links_error=None,
        decisions=DecisionRows([], []),
        decision_calls=[],
        decisions_error=None,
        watermark=0,
        watermark_reads=[],
        noted=[],
        note_answer=(True, ""),
        traces=[],
        commits={COMMIT: int((NOW - timedelta(days=3)).replace(tzinfo=UTC).timestamp())},
        mirror="/mirror",
        symbols=[],
    )

    def resolve_repository(org: str, ref: str) -> Any:
        if state.registry_unread:
            raise RegistryUnread("registry unread")
        return REPOSITORY if state.known and ref else None

    def repositories_by_id(org: str) -> dict[str, Any]:
        if state.registry_unread:
            raise RegistryUnread("registry unread")
        return {REPO_ID: REPOSITORY} if state.known else {}

    async def row_reach(org: str, ns: str, role: Role = Role.VIEWER) -> bool | None:
        return state.reach.get(ns, False)

    async def linked(org: str, repo_id: str, **kw: Any) -> LinkedViews:
        state.link_calls.append((repo_id, kw))
        if state.links_error:
            raise state.links_error
        return state.views

    async def decisions(org: str, trunk: str, paths: Any, *, limit: int) -> DecisionRows:
        state.decision_calls.append((trunk, list(paths), limit))
        if state.decisions_error:
            raise state.decisions_error
        return state.decisions

    async def watermark(org: str, ns: str, key: str) -> int:
        state.watermark_reads.append((org, ns, key))
        return state.watermark

    async def note(input: Any, org: str, ns: str, key: str, position: int, **kw: Any) -> Any:
        state.noted.append((org, ns, key, position, kw))
        return state.note_answer

    async def history_dir(cfg: Any, **kw: Any) -> tuple[str, str]:
        return (state.mirror, "") if state.mirror else ("", "no_mirror")

    async def resolve_commit(git_dir: str, rev: str) -> str:
        if rev.endswith("^1"):
            return "b" * 40  # the horizon's parent
        for sha in state.commits:
            if sha.startswith(rev):
                return sha
        raise ValueError(f"unknown revision {rev}")

    async def commit_time(git_dir: str, sha: str) -> int:
        return state.commits[sha]

    async def resolve_symbols(repo: Any, org: str, ns: str, **kw: Any) -> list[dict[str, Any]]:
        return state.symbols

    monkeypatch.setattr(repo_scope, "resolve_repository", resolve_repository)
    monkeypatch.setattr(repo_scope, "repositories_by_id", repositories_by_id)
    monkeypatch.setattr(
        repo_scope, "repo_for_namespace", lambda org, ns: CFG if ns == TRUNK else None
    )
    monkeypatch.setattr(authz, "row_reach", row_reach)
    monkeypatch.setattr(catch_up, "CodeRepo", lambda: repo)
    monkeypatch.setattr(catch_up, "require_code_intel", lambda: None)
    monkeypatch.setattr(catch_up, "_now", lambda: NOW)
    monkeypatch.setattr(run_links, "linked_runs", linked)
    monkeypatch.setattr(catch_up, "decisions_for_paths", decisions)
    monkeypatch.setattr(catch_up, "catch_up_watermark", watermark)
    monkeypatch.setattr(catch_up, "note_catch_up", note)
    monkeypatch.setattr(catch_up, "_resolve_symbols", resolve_symbols)
    monkeypatch.setattr(catch_up.mirrors, "history_dir", history_dir)
    monkeypatch.setattr(catch_up.gitrepo, "resolve_commit", resolve_commit)
    monkeypatch.setattr(catch_up.gitrepo, "commit_time", commit_time)
    monkeypatch.setattr(catch_up.settings, "code_pr_history_enabled", True)
    monkeypatch.setattr(catch_up.settings, "read_receipts_enabled", True)
    monkeypatch.setattr(catch_up, "schedule_code_trace", lambda **kw: state.traces.append(kw))
    return state


def _input(**kw: Any) -> CodeCatchUpInput:
    base: dict[str, Any] = {"org": ORG, "repo": "acme/api", "prefix": "src/"}
    return CodeCatchUpInput(**{**base, **kw})


def _numbers(out: CodeCatchUpOutput) -> list[int]:
    return [p.pr_number for g in out.groups for p in g.prs]


def _wire(out: CodeCatchUpOutput) -> dict[str, Any]:
    return out.model_dump(mode="json", exclude={"trace_run_id"})


# ------------------------------------------------------------------- the op


def test_the_op_is_an_experimental_handler_gated_viewer_read_refused_to_narrowed_tokens() -> None:
    op = OPERATIONS_BY_NAME["code.catch_up"]
    assert op.maturity == "experimental" and op.required_role == Role.VIEWER
    assert op.idempotent and op.skip_namespace_authz and op.row_scoped
    assert "code.catch_up" not in NARROW_SAFE_OPS and "code.catch_up" not in SCOPED_OPS
    assert "code.catch_up" in NARROW_REFUSED_OPS and not honours_read_scope("code.catch_up")
    # The Repositories page's Catch up tab calls it.
    assert "dashboard" in STATIC_REACH["code.catch_up"]


@pytest.mark.parametrize(
    "scope",
    [{}, {"path": "src/a.py", "prefix": "src/"}, {"path": " "}, {"path": "/"}],
)
async def test_a_call_names_exactly_one_scope(wired, scope: dict[str, str]) -> None:
    inp = CodeCatchUpInput(org=ORG, repo="acme/api", **scope)
    with pytest.raises(ValidationError):
        await catch_up.handle_code_catch_up(inp)
    assert not wired.repo.asked


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("since", "yesterday"),
        ("until", "last"),
        ("since", "2026-12-01#²"),
        ("until", "9999-12-31T23:59-01:00"),
    ],
)
async def test_a_bound_in_no_known_form_is_refused(wired, field: str, value: str) -> None:
    with pytest.raises(ValidationError):
        await catch_up.handle_code_catch_up(_input(**{field: value}))
    assert not wired.repo.asked


# ------------------------------------------------------------------- the repository


@pytest.mark.parametrize("case", ["unknown", "refused", "unverified", "registry_unread"])
@pytest.mark.parametrize("scope", [{}, {"prefix": ""}], ids=["scoped", "no_scope"])
async def test_an_unreadable_repository_answers_as_an_unknown_one(
    wired, case: str, scope: dict[str, str]
) -> None:
    if case == "unknown":
        wired.known = False
    elif case == "refused":
        wired.reach[TRUNK] = False
    elif case == "unverified":
        wired.reach[TRUNK] = None
    else:
        wired.registry_unread = True
    out = await catch_up.handle_code_catch_up(_input(remember=True, **scope))
    wired.known, wired.reach[TRUNK], wired.registry_unread = False, True, False
    unknown = await catch_up.handle_code_catch_up(_input(remember=True, **scope))
    assert out.model_dump(mode="json") == unknown.model_dump(mode="json")
    assert not out.coverage.indexed and out.repo == "" and out.trace_run_id == ""
    assert out.remember_cause == "nothing_returned"
    assert not wired.repo.asked and not wired.watermark_reads and not wired.noted
    assert not wired.traces


async def test_a_code_namespace_names_the_repository_without_repo(wired) -> None:
    out = await catch_up.handle_code_catch_up(_input(repo="", namespace=TRUNK))
    assert (out.repo, out.namespace, out.coverage.indexed) == ("acme/api", TRUNK, True)


async def test_pr_history_off_lists_nothing_and_reads_no_position(wired, monkeypatch) -> None:
    monkeypatch.setattr(catch_up.settings, "code_pr_history_enabled", False)
    out = await catch_up.handle_code_catch_up(_input())
    assert out.coverage.pr_history == "off" and out.coverage.indexed
    assert out.groups == [] and out.repo == "acme/api"
    assert not wired.repo.asked and not wired.watermark_reads
    assert wired.traces and wired.traces[0]["returned_ids"] == []


# ------------------------------------------------------------------- where the list starts


async def test_with_no_position_the_list_reads_the_last_thirty_days(wired) -> None:
    out = await catch_up.handle_code_catch_up(_input())
    assert (out.since_resolved, out.since_at, out.until_at) == (
        "default",
        "2026-11-15T09:00:00Z",
        "2026-12-15T09:00:00Z",
    )
    (asked,) = wired.repo.asked
    assert (asked["since_at"], asked["since_pr"], asked["until_at"]) == (
        datetime(2026, 11, 15, 9),
        0,
        None,
    )
    assert (asked["paths"], asked["dirs"], asked["branch"]) == ([], ["src/"], "main")
    assert wired.watermark_reads == [(ORG, TRUNK, "prefix:src/")]


async def test_the_callers_position_starts_the_list_after_its_pr(wired) -> None:
    at = datetime(2026, 12, 3, 10, 15)
    wired.watermark = cu.encode_cursor(at, 843)
    wired.repo.prs = [_pr(842, at), _pr(843, at), _pr(844, at), _pr(845, at + timedelta(1))]
    out = await catch_up.handle_code_catch_up(_input())
    assert out.since_resolved == "receipt" and out.since_at == "2026-12-03T10:15:00Z"
    assert _numbers(out) == [844, 845]  # a PR merged in the position's second is listed


async def test_a_date_since_reads_no_position(wired) -> None:
    out = await catch_up.handle_code_catch_up(_input(since="2026-12-01", until="2026-12-10"))
    assert out.since_resolved == "date" and not wired.watermark_reads
    (asked,) = wired.repo.asked
    assert (asked["since_at"], asked["until_at"]) == (
        datetime(2026, 12, 1),
        datetime(2026, 12, 10, 23, 59, 59),
    )
    assert out.until_at == "2026-12-10T23:59:59Z"


async def test_a_commit_since_starts_after_its_commit_second(wired) -> None:
    out = await catch_up.handle_code_catch_up(_input(since=COMMIT[:9], until=COMMIT[:12]))
    at = NOW - timedelta(days=3)
    assert out.since_resolved == "commit"
    (asked,) = wired.repo.asked
    assert (asked["since_at"], asked["since_pr"], asked["until_at"]) == (at, cu.AFTER_SECOND, at)


@pytest.mark.parametrize("case", ["no_mirror", "unknown_commit"])
async def test_a_commit_the_mirror_cannot_place_is_refused(wired, case: str) -> None:
    if case == "no_mirror":
        wired.mirror = ""
    with pytest.raises(ValidationError, match="pass a date"):
        await catch_up.handle_code_catch_up(_input(since="0123456789"))
    assert not wired.repo.asked


async def test_a_symbol_reads_the_files_that_define_it(wired) -> None:
    wired.symbols = [
        {"path": "src/billing/invoice.py"},
        {"path": "src/billing/invoice.py"},
        {"path": "src/api/views.py"},
    ]
    wired.repo.prs = [_pr(7, NOW - timedelta(days=1), "src/api/views.py")]
    out = await catch_up.handle_code_catch_up(_input(prefix="", symbol="Invoice.total"))
    (asked,) = wired.repo.asked
    assert asked["paths"] == ["src/billing/invoice.py", "src/api/views.py"]
    assert [g.module for g in out.groups] == ["src/api/"]
    assert wired.watermark_reads == [(ORG, TRUNK, "symbol:Invoice.total")]
    assert wired.traces[0]["returned_paths"] == asked["paths"] and out.causes == []


async def test_a_symbol_defined_in_more_files_than_read_names_the_cut(wired) -> None:
    files = [f"src/m{i:02}.py" for i in range(catch_up._SYMBOL_FILES + 1)]
    wired.symbols = [{"path": f} for f in files]
    out = await catch_up.handle_code_catch_up(_input(prefix="", symbol="total"))
    assert wired.repo.asked[0]["paths"] == files[:-1]
    assert out.causes == ["symbol_files_cut"]


async def test_a_symbol_the_index_does_not_hold_lists_nothing(wired) -> None:
    out = await catch_up.handle_code_catch_up(_input(prefix="", symbol="Nowhere"))
    assert out.groups == [] and not wired.repo.asked


async def test_the_whole_repository_reads_every_file(wired) -> None:
    await catch_up.handle_code_catch_up(_input(prefix="/"))
    assert (wired.repo.asked[0]["dirs"], wired.watermark_reads[0][2]) == ([""], "prefix:/")


# ------------------------------------------------------------------- the list


async def test_prs_are_grouped_by_module_and_listed_oldest_first(wired) -> None:
    day = NOW - timedelta(days=5)
    wired.repo.prs = [
        _pr(9, day + timedelta(hours=2), "src/db/a.py"),
        _pr(8, day + timedelta(hours=1), "src/api/a.py", "src/api/b.py", "src/db/c.py"),
        _pr(3, day, "src/db/b.py"),
    ]
    out = await catch_up.handle_code_catch_up(_input())
    assert [(g.module, [p.pr_number for p in g.prs]) for g in out.groups] == [
        ("src/api/", [8]),
        ("src/db/", [3, 9]),
    ]
    pr = out.groups[0].prs[0]
    assert (pr.title, pr.author, pr.merged_at, pr.url) == (
        "Change 8",
        "alice",
        "2026-12-10T10:00:00Z",
        "https://github.com/acme/api/pull/8",
    )
    assert out.coverage.pr_history_from == "2025-11-03"
    assert not out.truncated and out.next_since == ""


async def test_a_full_page_names_the_since_that_lists_the_rest(wired) -> None:
    at = NOW - timedelta(days=2)
    wired.repo.prs = [_pr(n, at) for n in range(1, 6)]
    out = await catch_up.handle_code_catch_up(_input(limit=3))
    assert _numbers(out) == [1, 2, 3] and out.truncated
    assert wired.repo.asked[0]["limit"] == 4  # one more than the page tells a full one
    assert out.next_since == cu.cursor_token(at, 3)
    rest = await catch_up.handle_code_catch_up(_input(limit=3, since=out.next_since))
    assert _numbers(rest) == [4, 5] and not rest.truncated and rest.since_resolved == "date"


async def test_a_page_of_exactly_limit_is_not_truncated(wired) -> None:
    wired.repo.prs = [_pr(n, NOW - timedelta(days=1)) for n in (1, 2)]
    out = await catch_up.handle_code_catch_up(_input(limit=2))
    assert _numbers(out) == [1, 2] and not out.truncated and out.next_since == ""


async def test_the_trace_names_the_prs_never_a_run(wired) -> None:
    wired.repo.prs = [_pr(812, NOW - timedelta(days=1))]
    wired.views = LinkedViews({812: [_run()]}, 0, ())
    await catch_up.handle_code_catch_up(_input(consumer="claude-code"))
    (trace,) = wired.traces
    assert trace["returned_ids"] == ["pr:812"] and trace["query"] == "prefix:src/"
    assert (trace["route"], trace["returned_paths"]) == ("catch_up", ["src/"])


# ------------------------------------------------------------------- remembering


async def test_a_read_moves_no_position(wired) -> None:
    wired.repo.prs = [_pr(812, NOW - timedelta(days=1))]
    out = await catch_up.handle_code_catch_up(_input())
    assert (out.remembered, out.remember_cause) == (False, "not_requested")
    assert wired.noted == []


async def test_remember_keeps_the_newest_pr_listed(wired) -> None:
    at = NOW - timedelta(days=1)
    wired.repo.prs = [_pr(811, at - timedelta(hours=1)), _pr(812, at), _pr(813, at)]
    out = await catch_up.handle_code_catch_up(_input(remember=True, limit=2))
    assert (out.remembered, out.remember_cause) == (True, "")
    position = cu.encode_cursor(at, 812)
    assert wired.noted == [(ORG, TRUNK, "prefix:src/", position, {"past_kept": True})]


@pytest.mark.parametrize("since", ["2026-12-01", "2026-12-01T00:00:00Z#5", COMMIT[:9]])
async def test_a_list_from_a_date_or_a_commit_has_its_position_checked(wired, since: str) -> None:
    """It can end before the caller's position, which then stays (`already_past`)."""
    wired.repo.prs = [_pr(812, NOW - timedelta(hours=1))]
    wired.note_answer = (False, "already_past")
    out = await catch_up.handle_code_catch_up(_input(remember=True, since=since))
    assert (out.remembered, out.remember_cause) == (False, "already_past")
    assert [kw for *_, kw in wired.noted] == [{"past_kept": False}]


async def test_remember_with_nothing_listed_keeps_nothing(wired) -> None:
    out = await catch_up.handle_code_catch_up(_input(remember=True))
    assert (out.remembered, out.remember_cause) == (False, "nothing_returned")
    assert wired.noted == []


@pytest.mark.parametrize(
    "cause", ["receipts_off", "replicas_behind", "already_past", "write_failed"]
)
async def test_a_position_not_kept_says_why_and_the_list_is_served(wired, cause: str) -> None:
    wired.repo.prs = [_pr(812, NOW - timedelta(days=1))]
    wired.note_answer = (False, cause)
    out = await catch_up.handle_code_catch_up(_input(remember=True))
    assert (out.remembered, out.remember_cause) == (False, cause)
    assert _numbers(out) == [812]


async def test_receipts_off_reads_the_default_window_and_says_so(wired, monkeypatch) -> None:
    monkeypatch.setattr(catch_up.settings, "read_receipts_enabled", False)
    out = await catch_up.handle_code_catch_up(_input())
    assert out.coverage.receipts == "off"


# ------------------------------------------------------------------- what each PR carries


async def test_a_stored_brief_gives_the_headline_and_the_most_called_definitions(wired) -> None:
    wired.repo.prs = [_pr(812, NOW - timedelta(days=1))]
    rows = [{"qualified_name": f"f{i}", "path": "src/a.py", "fan_in": i} for i in range(0, 13)] + [
        "not a row"
    ]
    wired.repo.briefs = {
        812: {"symbols_note": "3 functions changed", "symbol_rows": json.dumps(rows)}
    }
    out = await catch_up.handle_code_catch_up(_input())
    pr = out.groups[0].prs[0]
    assert (pr.headline, pr.brief_stored) == ("3 functions changed", True)
    assert [c.symbol for c in pr.callers_changed] == [f"f{i}" for i in range(12, 2, -1)]
    assert wired.repo.brief_reads == [[812]]


async def test_a_pr_without_a_stored_brief_has_no_headline(wired) -> None:
    wired.repo.prs = [_pr(812, NOW - timedelta(days=1))]
    wired.repo.briefs = {812: {"symbols_note": "x", "symbol_rows": "{not json"}}
    out = await catch_up.handle_code_catch_up(_input())
    assert out.groups[0].prs[0].callers_changed == []
    wired.repo.briefs = {}
    out = await catch_up.handle_code_catch_up(_input())
    pr = out.groups[0].prs[0]
    assert (pr.headline, pr.brief_stored, pr.callers_changed) == ("", False, [])


async def test_runs_are_listed_by_goal_with_their_checks_and_decisions_at_the_pr(wired) -> None:
    wired.repo.prs = [_pr(812, NOW - timedelta(days=1))]
    wired.views = LinkedViews({812: [_run(), _run(run_id="run-2", checks=None)]}, 0, ())
    out = await catch_up.handle_code_catch_up(_input())
    pr = out.groups[0].prs[0]
    assert [r.run_id for r in pr.runs] == ["run-1", "run-2"]
    assert all(r.checks is None and r.decisions is None for r in pr.runs)
    assert pr.runs[0].goal == "Fix the rounding of totals"
    assert pr.checks.model_dump() == {"passed": 1, "failed": 1, "names": ["pytest", "lint"]}
    (ref,) = pr.decisions
    assert (ref.memory_key, ref.namespace, ref.via, ref.run_id, ref.line) == (
        "decision:rounding",
        "team-a",
        "run",
        "run-1",
        "how to round -> half to even",
    )
    repo_id, kw = wired.link_calls[0]
    assert repo_id == REPO_ID and kw["prs"] == [812] and kw["with_checks"]
    assert (kw["decisions_per_run"], kw["decision_runs"], kw["per_pr"], kw["most"]) == (
        5,
        40,
        5,
        200,
    )


async def test_an_unreadable_linked_run_answers_as_no_link(wired, monkeypatch) -> None:
    """The real views over one link in a namespace the caller cannot read, against no link
    at all: the same answer."""
    links: list[dict[str, Any]] = []
    _real_links(monkeypatch, links)
    Reads(monkeypatch, [], readable={"team-secret": False}, repository=REPOSITORY)
    wired.repo.prs = [_pr(812, NOW - timedelta(days=1))]
    links.append(_hidden_link())
    hidden = _wire(await catch_up.handle_code_catch_up(_input()))
    links.clear()
    plain = _wire(await catch_up.handle_code_catch_up(_input()))
    assert hidden == plain and hidden["groups"][0]["prs"][0]["runs"] == []
    assert "run-hidden" not in str(hidden) and "team-secret" not in str(hidden)


@pytest.mark.parametrize("maintainer", [True, False])
async def test_a_maintainer_reads_the_presence_of_a_linked_run_it_cannot_read(
    wired, monkeypatch, maintainer: bool
) -> None:
    """A run in a namespace the caller cannot read, which chose presence and named PR 812
    itself: the repository's maintainer reads it in goal form as presence, its checks
    summed up at the pull request and no decision of it read; a reader of the code index
    alone gets the answer of a PR no run is linked to."""
    links: list[dict[str, Any]] = []
    _real_links(monkeypatch, links)
    reads = Reads(
        monkeypatch,
        [_head("team-secret", "run-hidden")],
        readable={"team-secret": False},
        maintainer=maintainer,
        repository=REPOSITORY,
    )
    wired.repo.prs = [_pr(812, NOW - timedelta(days=1))]
    links.append(_hidden_link(link_source="explicit", link_presence="on"))
    seen = _wire(await catch_up.handle_code_catch_up(_input()))
    assert reads.decision_reads == []
    (pr,) = seen["groups"][0]["prs"]
    if not maintainer:
        links.clear()
        assert seen == _wire(await catch_up.handle_code_catch_up(_input()))
        assert pr["runs"] == []
        return
    (run,) = pr["runs"]
    assert run["presence_only"] is True and set(run) <= LINKED_PRESENCE_KEYS
    assert "checks" not in run and "goal" not in run
    assert pr["checks"] == {"passed": 1, "failed": 0, "names": ["pytest"]}
    assert not [t for t in FREE_TEXT if t in str(seen)]


def _real_links(monkeypatch: pytest.MonkeyPatch, links: list[dict[str, Any]]) -> None:
    """The real `run_links.linked_runs` and builder over `links`, PR 812's."""

    async def for_prs(org: str, repo_id: str, prs: Any) -> list[dict[str, Any]]:
        return links

    async def direct(org: str, repo_id: str, shas: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(run_links, "linked_runs", REAL_LINKED_RUNS)
    monkeypatch.setattr(run_links, "for_prs", for_prs)
    monkeypatch.setattr(run_links, "direct_for_shas", direct)


def _hidden_link(**over: Any) -> dict[str, Any]:
    """A link of PR 812 to a run in `team-secret`, which the caller does not read."""
    return {
        "pr_number": 812,
        "namespace": "team-secret",
        "run_id": "run-hidden",
        "link_source": "trailer",
        "link_actor": "human:eve",
        "link_client": "codex",
        "link_presence": "off",
        **over,
    }


async def test_decisions_come_from_the_prs_files_then_its_runs_at_most_five(wired) -> None:
    wired.repo.prs = [
        _pr(812, NOW - timedelta(days=1), "src/a.py", "src/b.py"),
        _pr(813, NOW - timedelta(hours=1), "src/c.py"),
    ]
    # the read serves every row its files hold; a PR lists those of its own files
    wired.decisions = DecisionRows(
        [
            _decision("d1", "src/a.py"),
            _decision("c1", "src/b.py", tags=("constraint",)),
            _decision("d3", "src/a.py"),
            _decision("d2", "src/c.py"),
            _decision("d4", "src/a.py"),
        ],
        [],
    )
    runs = [
        # a run in the code namespace citing a decision the files list
        _run(
            namespace=TRUNK,
            decisions=[{"memory_key": "d1", "namespace": TRUNK, "scenario": "same key"}],
        ),
        _run(
            run_id="run-2",
            decisions=[{"memory_key": "r1", "namespace": "team-a", "scenario": "s"}],
        ),
        _run(
            run_id="run-3",
            decisions=[
                {"memory_key": "r1", "namespace": "team-a", "scenario": "s"},
                {"memory_key": "r2", "namespace": "team-a", "scenario": "t"},
            ],
        ),
    ]
    wired.views = LinkedViews({812: runs}, 0, ())
    out = await catch_up.handle_code_catch_up(_input())
    first, second = out.groups[0].prs
    assert [(d.memory_key, d.kind, d.via) for d in first.decisions] == [
        ("d1", "decision", "path"),
        ("c1", "constraint", "path"),
        ("d3", "decision", "path"),
        ("d4", "decision", "path"),
        ("r1", "decision", "run"),
    ]
    assert [d.memory_key for d in second.decisions] == ["d2"]
    (trunk, paths, limit) = wired.decision_calls[0]
    assert trunk == TRUNK and paths == ["src/a.py", "src/b.py", "src/c.py"]
    assert limit == 20 * PER_PATH_ROWS  # every row the reads of 20 files can return


async def test_the_decisions_of_the_twenty_most_changed_files_are_read(wired) -> None:
    at = NOW - timedelta(days=1)
    files = [f"src/f{i:02}.py" for i in range(25)]
    wired.repo.prs = [_pr(1, at, *files), _pr(2, at, "src/f24.py")]
    out = await catch_up.handle_code_catch_up(_input())
    paths = wired.decision_calls[0][1]
    assert len(paths) == 20 and paths[0] == "src/f24.py"
    assert out.causes == ["decision_paths_cut"]


# ------------------------------------------------------------------- partial answers


async def test_an_unread_brief_is_named_and_the_list_served(wired) -> None:
    wired.repo.prs = [_pr(812, NOW - timedelta(days=1))]
    wired.repo.brief_error = RuntimeError("down")
    out = await catch_up.handle_code_catch_up(_input())
    assert out.causes == ["briefs_unread"] and _numbers(out) == [812]


async def test_unread_runs_are_named_and_the_list_served(wired) -> None:
    wired.repo.prs = [_pr(812, NOW - timedelta(days=1))]
    wired.links_error = RuntimeError("down")
    out = await catch_up.handle_code_catch_up(_input())
    assert out.causes == ["runs_unread"] and out.groups[0].prs[0].runs == []


async def test_the_parts_a_run_view_could_not_read_are_named(wired) -> None:
    wired.repo.prs = [_pr(812, NOW - timedelta(days=1))]
    causes = ("checks_unread", "decisions_unread", "decisions_cut")
    wired.views = LinkedViews({812: [_run()]}, 0, causes)
    wired.decisions_error = RuntimeError("down")
    out = await catch_up.handle_code_catch_up(_input())
    assert out.causes == [
        "checks_unread",
        "run_decisions_unread",
        "run_decisions_cut",
        "decisions_unread",
    ]


async def test_runs_the_answers_bounds_leave_out_are_counted_at_their_pr(wired) -> None:
    wired.repo.prs = [
        _pr(812, NOW - timedelta(days=1)),
        _pr(813, NOW - timedelta(hours=2)),
        _pr(814, NOW - timedelta(hours=1)),
    ]
    wired.views = LinkedViews({812: [_run()]}, 0, (), left_out={812: 1, 814: 2})
    out = await catch_up.handle_code_catch_up(_input())
    prs = out.groups[0].prs
    assert [(p.pr_number, len(p.runs), p.runs_left_out) for p in prs] == [
        (812, 1, 1),
        (813, 0, 0),
        (814, 0, 2),
    ]
    assert out.causes == []
    (_, asked) = wired.link_calls[0]
    assert (asked["per_pr"], asked["most"]) == (5, 200)


async def test_unread_decisions_are_named_and_the_list_served(wired) -> None:
    wired.repo.prs = [_pr(812, NOW - timedelta(days=1))]
    wired.decisions_error = RuntimeError("down")
    out = await catch_up.handle_code_catch_up(_input())
    assert out.causes == ["decisions_unread"] and _numbers(out) == [812]


async def test_an_unread_horizon_leaves_its_day_unknown(wired) -> None:
    async def failed(*a: Any, **kw: Any) -> Any:
        raise RuntimeError("down")

    wired.repo.ledger_horizon_row = failed
    wired.repo.prs = [_pr(812, NOW - timedelta(days=1))]
    out = await catch_up.handle_code_catch_up(_input())
    assert out.coverage.pr_history_from == "" and out.causes == [] and _numbers(out) == [812]


async def test_where_the_history_begins_is_read_once_and_never_from_the_mirror(
    wired, monkeypatch
) -> None:
    reads: list[str] = []
    found = wired.repo.horizon

    async def horizon_row(org: str, ns: str, *, branch: str) -> Any:
        reads.append(ns)
        return found

    async def no_mirror(cfg: Any, **kw: Any) -> tuple[str, str]:
        raise AssertionError("the mirror is read")

    wired.repo.ledger_horizon_row = horizon_row
    monkeypatch.setattr(catch_up.mirrors, "history_dir", no_mirror)
    wired.repo.prs = [_pr(812, NOW - timedelta(days=1))]
    for _ in range(2):
        out = await catch_up.handle_code_catch_up(_input())
        assert out.coverage.pr_history_from == OLDEST.date().isoformat() and out.causes == []
    assert reads == [TRUNK]


async def test_an_optional_read_past_the_budget_is_cut(wired, monkeypatch) -> None:
    async def slow(*a: Any, **kw: Any) -> Any:
        await asyncio.sleep(5)

    monkeypatch.setattr(catch_up, "request_time_left_s", lambda op: 0.35)
    wired.repo.prs = [_pr(812, NOW - timedelta(days=1))]
    wired.repo.review_brief_heads = slow
    out = await catch_up.handle_code_catch_up(_input())
    assert out.causes == ["briefs_unread"] and _numbers(out) == [812]


async def test_a_failed_list_read_raises(wired) -> None:
    async def failed(*a: Any, **kw: Any) -> Any:
        raise RuntimeError("ledger down")

    wired.repo.prs_merged_after = failed
    with pytest.raises(RuntimeError, match="ledger down"):
        await catch_up.handle_code_catch_up(_input(remember=True))
    assert wired.noted == []
