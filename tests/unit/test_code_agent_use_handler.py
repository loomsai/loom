"""`handle_code_agent_use` over stubbed reach and statements: the answer's shape, whose
sessions it says are visible, the cache, and a scope too big for the budget."""

from __future__ import annotations

import asyncio
import math
from datetime import UTC, date, datetime
from types import SimpleNamespace
from typing import Any

import pytest

from server.code.api.models_agent_use import CodeAgentUseInput, CodeAgentUseOutput
from server.code.app import agent_use as app
from server.code.app.reach import CodeReach
from server.code.domain import agent_use as au
from server.core import ch, request_work
from server.core.errors import BackendTimeoutError, ScopeTooLargeError
from server.observability import degradations
from server.settings import settings

ORG = "o"
WEEK = date(2026, 12, 7)
NOW = datetime(2026, 12, 9, 12, 30, 15, tzinfo=UTC)
CONFIGS = [
    SimpleNamespace(org=ORG, namespace="api", git_dir="/m/api", repo="acme/api"),
    SimpleNamespace(org=ORG, namespace="api-rel", git_dir="/m/api", repo="acme/api"),
    SimpleNamespace(org=ORG, namespace="web", git_dir="/m/web", repo="acme/web"),
]


class _Repo:
    """Every report statement, answering canned rows, counting its calls and keeping the
    deadline each was given."""

    def __init__(self) -> None:
        self.calls: list[str] = []
        self.own_asked: list[list[str]] = []
        self.fail: BaseException | None = None
        self.timeouts: list[float] = []
        self.legacy = 0

    async def scope_activity(self, *a: Any, **kw: Any) -> dict[str, tuple[int, int]]:
        self.calls.append("activity")
        self.timeouts.append(ch.statement_timeout_var.get())
        return {"api": (10, 2), "api-rel": (1, 0), "web": (3, 1)}

    async def _row(self, name: str, value: Any) -> Any:
        self.calls.append(name)
        self.timeouts.append(ch.statement_timeout_var.get())
        if self.fail is not None:
            raise self.fail
        return value

    async def funnel_rows(self, q: au.ReportQuery) -> list[au.FunnelRow]:
        first = datetime(2026, 12, 8, 10, tzinfo=UTC)
        return await self._row(
            "funnel",
            [
                au.FunnelRow("acme/api", "claude-code", WEEK, "answered", "", 8, 0, first),
                au.FunnelRow(
                    "acme/api", "claude-code", WEEK, "ran_locally", "modified", 2, 9, first
                ),
                au.FunnelRow("acme/web", "codex", WEEK, "answered", "", 1, 0, first),
            ],
        )

    async def answer_outcome_rows(self, q: au.ReportQuery) -> list[au.AnswerGroup]:
        return await self._row(
            "answers", [au.AnswerGroup("acme/api", "claude-code", WEEK, "Read", 1, 8, 80, 400)]
        )

    async def top_answer_paths(self, q: au.ReportQuery) -> list[au.TopPath]:
        return await self._row(
            "paths",
            [au.TopPath(namespace="api", path="a.py", answers=2, re_ran=1, worked_around=0)],
        )

    async def direct_call_rows(self, q: au.ReportQuery) -> list[au.DirectCalls]:
        return await self._row("direct", [])

    async def mcp_follow_rows(self, q: au.ReportQuery) -> list[au.McpFollows]:
        return await self._row("follows", [])

    async def session_counts(self, q: au.ReportQuery) -> list[au.SessionCount]:
        return await self._row(
            "sessions",
            [
                au.SessionCount("acme/api", "claude-code", WEEK, 2),
                au.SessionCount("", "claude-code", date(1970, 1, 1), 2),
            ],
        )

    async def legacy_shunt_count(self, q: au.ReportQuery) -> int:
        return await self._row("legacy", self.legacy)

    async def has_rows_before(self, q: au.ReportQuery) -> int:
        return await self._row("before", 1)

    async def has_own_rows(self, q: au.ReportQuery, own: list[str]) -> int:
        self.own_asked.append(own)
        return await self._row("own", 0)


@pytest.fixture
def repo(monkeypatch: pytest.MonkeyPatch) -> _Repo:
    stub = _Repo()
    monkeypatch.setattr(app, "CodeRepo", lambda: stub)
    monkeypatch.setattr("server.code.domain.index.repos.configured_repos", lambda: CONFIGS)
    monkeypatch.setattr(app, "configured_repos", lambda: CONFIGS)
    # The report's window and its cache key end at the current minute: a fixed clock
    # keeps a test's calls in one minute.
    monkeypatch.setattr(app, "utc_now", lambda: NOW)
    monkeypatch.setattr(settings, "code_trace_log_enabled", True)
    monkeypatch.setattr(settings, "latency_budget_multiplier", 1.0)
    app._REPORT_CACHE.clear()
    return stub


def reach_of(monkeypatch: pytest.MonkeyPatch, *, admin: set[str]) -> None:
    async def code_reach(org: str) -> CodeReach:
        return CodeReach(readable=frozenset({"api", "api-rel", "web"}), admin=frozenset(admin))

    monkeypatch.setattr(app, "code_reach", code_reach)


def own_of(monkeypatch: pytest.MonkeyPatch, result: list[str] | Exception) -> None:
    async def own(org: str) -> list[str]:
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(app, "own_actor_spellings", own)


def call(**kw: Any) -> CodeAgentUseOutput:
    """One request: its own degradations and its own latency budget."""

    async def run() -> CodeAgentUseOutput:
        degradations.begin()
        request_work.begin()
        return await app.handle_code_agent_use(CodeAgentUseInput(org=ORG, **kw))

    return asyncio.run(run())


def test_rows_and_totals_of_every_readable_repository(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    reach_of(monkeypatch, admin={"api", "api-rel", "web"})
    out = call()
    assert out.scope == "readable" and out.sessions_visible == "all"
    assert [(r.repo, r.client, r.checked) for r in out.rows] == [
        ("acme/api", "claude-code", 10),
        ("acme/web", "codex", 1),
    ]
    assert out.rows[0].namespaces == ["api", "api-rel"]
    assert [(t.client, t.sessions, t.repo) for t in out.totals] == [
        ("claude-code", 2, ""),
        ("codex", 0, ""),
    ]
    assert out.rows[0].tokens_saved_net == 400
    assert out.first_event == date(2026, 12, 8)
    assert [p.path for p in out.top_paths] == ["a.py"]
    assert out.empty_reason == ""
    assert out.summary.startswith("2 repositories, 28 days: 11 reads and searches checked")
    assert out.method == au.METHOD
    assert "own" not in repo.calls and repo.own_asked == []


def test_a_reader_who_maintains_not_every_repository_sees_own_sessions(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    reach_of(monkeypatch, admin={"api", "api-rel"})
    own_of(monkeypatch, ["bob"])
    out = call()
    assert out.sessions_visible == "own"
    assert repo.own_asked == [["bob"]]
    assert [n.code for n in out.notes if n.code == "no_own_sessions"] == ["no_own_sessions"]
    reach_of(monkeypatch, admin=set())
    assert call(namespace="web").sessions_visible == "own"


def test_unread_own_spellings_give_aggregates_only_and_a_degradation(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    reach_of(monkeypatch, admin=set())
    own_of(monkeypatch, RuntimeError("alias read failed"))

    async def run() -> tuple[CodeAgentUseOutput, list[str]]:
        degradations.begin()
        request_work.begin()
        out = await app.handle_code_agent_use(CodeAgentUseInput(org=ORG))
        return out, degradations.current()

    out, noted = asyncio.run(run())
    assert out.rows and repo.own_asked == []
    assert any("own_actor_spellings_unread" in n for n in noted)
    # No session was looked for, so none is said to be missing.
    assert "no_own_sessions" not in [n.code for n in out.notes]
    assert len(app._REPORT_CACHE._items) == 0  # a degraded answer is not kept


@pytest.mark.parametrize(
    ("cap", "value", "kw"),
    [
        # The stub's three funnel rows reach the statement's LIMIT; no other list does.
        ("server.code.app.agent_use.ROW_CAP", 3, {}),
        # namespace="api" has two active namespaces, one more than a repository keeps.
        ("server.code.domain.agent_use.MAX_SCOPE_NAMESPACES", 1, {"namespace": "api"}),
    ],
    ids=["statement_rows", "repository_namespaces"],
)
def test_a_capped_read_is_noted_and_not_kept(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch, cap: str, value: int, kw: dict[str, str]
) -> None:
    reach_of(monkeypatch, admin={"api", "api-rel", "web"})
    monkeypatch.setattr(cap, value)

    async def run() -> list[str]:
        degradations.begin()
        request_work.begin()
        await app.handle_code_agent_use(CodeAgentUseInput(org=ORG, **kw))
        return degradations.current()

    assert "code_index: agent_use_rows_capped" in asyncio.run(run())
    assert len(app._REPORT_CACHE._items) == 0


def test_a_failed_statement_stops_the_others_and_is_raised_unchanged(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    reach_of(monkeypatch, admin={"api", "api-rel", "web"})
    failed = Exception("Code: 241. DB::Exception: Memory limit exceeded")
    stopped: list[str] = []

    async def fails(q: au.ReportQuery) -> list[au.FunnelRow]:
        raise failed

    async def waits(q: au.ReportQuery) -> list[au.SessionCount]:
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            stopped.append("sessions")
            raise
        return []

    monkeypatch.setattr(repo, "funnel_rows", fails)
    monkeypatch.setattr(repo, "session_counts", waits)

    async def run() -> BaseException:
        degradations.begin()
        request_work.begin()
        with pytest.raises(Exception) as raised:
            await app.handle_code_agent_use(CodeAgentUseInput(org=ORG))
        # Stopped before the error left the handler, not when the loop closes.
        assert stopped == ["sessions"]
        return raised.value

    assert asyncio.run(run()) is failed


def test_a_cache_hit_reads_no_table_and_the_key_follows_reach(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    reach_of(monkeypatch, admin={"api", "api-rel", "web"})
    first = call(namespace="api")
    seen = len(repo.calls)
    assert call(namespace="api") == first
    assert len(repo.calls) == seen
    reach_of(monkeypatch, admin={"api"})
    own_of(monkeypatch, ["bob"])
    assert call(namespace="api").sessions_visible == "own"
    assert len(repo.calls) > seen


def test_trace_log_off_is_noted_and_names_an_empty_report(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    reach_of(monkeypatch, admin={"api", "api-rel", "web"})
    monkeypatch.setattr(settings, "code_trace_log_enabled", False)
    out = call()
    assert out.notes[0].code == "trace_log_off" and out.empty_reason == ""
    out = call(namespace="api", branch="nowhere")
    assert out.empty_reason == "trace_log_off"
    assert out.summary.startswith("Code lookups and hook events are not recorded")


def test_older_plugins_decisions_are_read_only_when_the_unknown_client_is_counted(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    reach_of(monkeypatch, admin={"api", "api-rel", "web"})
    repo.legacy = 3
    # Their rows name no client, so a report for codex alone neither reads nor notes them.
    out = call(client="codex")
    assert "legacy" not in repo.calls
    assert "client_unknown_events" not in [n.code for n in out.notes]
    for client in ("unknown", ""):
        notes = {n.code: n for n in call(client=client).notes}
        assert notes["client_unknown_events"].detail["legacy_decisions"] == "3"
    assert repo.calls.count("legacy") == 2


def test_no_readable_repository_is_an_empty_answer_not_a_refusal(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    reach_of(monkeypatch, admin=set())
    out = call(namespace="elsewhere")
    assert (out.rows, out.empty_reason, out.sessions_visible) == (
        [],
        "no_readable_repositories",
        "own",
    )
    assert repo.calls == []


@pytest.mark.parametrize(
    "error",
    [
        Exception("Code: 159. DB::Exception: Timeout exceeded: elapsed 2.9 seconds"),
        BackendTimeoutError("read ran past its bound", statement_class="read", timeout_s=3),
    ],
)
def test_a_scope_too_big_for_the_budget_is_a_422_naming_how_to_narrow_it(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    reach_of(monkeypatch, admin={"api", "api-rel", "web"})
    repo.fail = error
    with pytest.raises(ScopeTooLargeError) as raised:
        call()
    # A 4xx: no SDK resends the same scope, which would run out of time again.
    assert (raised.value.status_code, raised.value.code) == (422, "SCOPE_TOO_LARGE")
    assert "retry_after_s" not in raised.value.extra
    text = str(raised.value)
    assert "since_days" in text and "one branch" in text and "one client" in text


def test_another_error_is_raised_unchanged(repo: _Repo, monkeypatch: pytest.MonkeyPatch) -> None:
    reach_of(monkeypatch, admin={"api", "api-rel", "web"})
    repo.fail = Exception("Code: 60. DB::Exception: Unknown table")
    with pytest.raises(Exception, match="Code: 60"):
        call()


def test_statements_get_what_is_left_of_the_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    asked: list[str] = []
    left = iter([2.0, 0.2, math.inf])

    def time_left(op: str) -> float:
        asked.append(op)
        return next(left)

    monkeypatch.setattr(app, "request_time_left_s", time_left)

    async def read() -> float:
        return ch.statement_timeout_var.get()

    assert asyncio.run(app.report_reads(app.OP, read)) == 2.0
    assert asyncio.run(app.report_reads(app.OP, read)) == app._MIN_STATEMENT_S
    # No request bound (a test, a worker): the deadline outside the block, unchanged.
    assert asyncio.run(app.report_reads(app.OP, read)) == ch.statement_timeout_var.get()
    assert asked == [app.OP] * 3


def test_the_activity_read_and_the_statements_share_the_ops_budget(
    repo: _Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    reach_of(monkeypatch, admin={"api", "api-rel", "web"})
    call()
    activity, *statements = repo.timeouts
    # One deadline for every statement: what the activity read left of the op's 3 s.
    assert len(statements) == 8 and len(set(statements)) == 1
    assert 3.0 >= activity >= statements[0] >= app._MIN_STATEMENT_S
