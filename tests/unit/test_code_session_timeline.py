"""`code.session_timeline`: the merge order and its pages, truncation, each answer's
outcome, the unattributed lane, the compare, and the cache. The domain functions run on
built rows; the handler runs over stubbed reach, spellings and statements (the SQL's own
rules are in test_code_session_timeline_sql.py)."""

from __future__ import annotations

import asyncio
import itertools
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest
from pydantic import ValidationError

from server.code.api.models_agent_use import (
    CodeSessionTimelineInput,
    CodeSessionTimelineOutput,
    TimelineStep,
)
from server.code.app import session_timeline as app
from server.code.app.reach import CodeReach
from server.code.domain import session_timeline as tl
from server.code.domain.agent_use import Window
from server.core import request_work
from server.core.errors import CursorFiltersChangedError, CursorInvalidError
from server.core.errors import ValidationError as RequestInvalid
from server.observability import degradations
from server.settings import settings

ORG = "o"
# ns-a and ns-a-rel are branches of acme/api; ns-b is acme/web.
CONFIGS = [
    SimpleNamespace(org=ORG, namespace="ns-a", git_dir="/m/api", repo="acme/api"),
    SimpleNamespace(org=ORG, namespace="ns-a-rel", git_dir="/m/api", repo="acme/api"),
    SimpleNamespace(org=ORG, namespace="ns-b", git_dir="/m/web", repo="acme/web"),
]
READABLE = frozenset({"ns-a", "ns-a-rel", "ns-b"})
NOW = datetime(2026, 12, 13, 8, 0, 30, 400000, tzinfo=UTC)
T0 = datetime(2026, 12, 13, 6, 0, 0, tzinfo=UTC)
ALICE, BOB = "user:alice", "user:bob"
_SEQ = itertools.count(1)


def ev(at: datetime, **kw: Any) -> tl.HookEventRow:
    """A hook event; its id leads with its milliseconds, as a hook's does."""
    ms = int(at.timestamp() * 1000)
    row = tl.HookEventRow(
        ts=at,
        namespace="ns-a",
        client="claude-code",
        actor=ALICE,
        event_id=f"{ms:012x}{next(_SEQ):08x}",
        tool="Read",
        path="src/a.py",
        start_line=0,
        end_line=0,
        decision="ran_locally",
        reason="targeted_span",
        follow="none",
        follows_event="",
        follows_trace="",
        answer_op="",
        answer_tool="",
        trace_run_id="",
        redacted=False,
    )
    return replace(row, **kw)


def call(at: datetime, **kw: Any) -> tl.CodeCallRow:
    """A code call; its time is whole seconds, as a trace row's is."""
    row = tl.CodeCallRow(
        ts=at.replace(microsecond=0),
        namespace="ns-a",
        client="claude-code",
        actor=ALICE,
        op="code.search",
        query="where is auth",
        query_hidden=False,
        route="hybrid",
        returned_paths=(),
        returned_ids=(),
        result_count=0,
        abstain=False,
        origin="tool",
        trace_run_id=f"t{next(_SEQ):06d}",
        redacted=False,
    )
    return replace(row, **kw)


def merged(*rows: tl.HookEventRow | tl.CodeCallRow) -> tl.Merged:
    events = sorted((r for r in rows if isinstance(r, tl.HookEventRow)), key=lambda r: r.ts)
    calls = sorted((r for r in rows if isinstance(r, tl.CodeCallRow)), key=lambda r: r.ts)
    return tl.merge(events, calls, {"ns-a": "acme/api"})


def outcomes(*rows: tl.HookEventRow | tl.CodeCallRow) -> dict[str, str]:
    """Each step's outcome by its event or trace id."""
    return {s.event_id or s.trace_run_id: s.outcome for s in merged(*rows).steps}


# ---- the merge ------------------------------------------------------------------------------


def test_a_call_comes_before_the_events_of_its_second_and_events_keep_their_ms_order() -> None:
    late, early = ev(T0 + timedelta(milliseconds=900)), ev(T0 + timedelta(milliseconds=100))
    before = ev(T0 - timedelta(milliseconds=500))
    same_second, next_second = call(T0, trace_run_id="t-z"), call(T0 + timedelta(seconds=1))
    out = merged(late, next_second, early, same_second, before)
    assert [(s.kind, s.event_id or s.trace_run_id) for s in out.steps] == [
        ("local", before.event_id),
        ("code_call", "t-z"),
        ("local", early.event_id),
        ("local", late.event_id),
        ("code_call", next_second.trace_run_id),
    ]
    assert not out.truncated
    assert {s.repo for s in out.steps} == {"acme/api"}


def test_more_than_5000_rows_in_either_list_keeps_the_first_5000() -> None:
    events = [ev(T0 + timedelta(milliseconds=i)) for i in range(tl.STEP_CAP + 1)]
    out = tl.merge(events, [], {})
    assert (len(out.steps), out.truncated) == (tl.STEP_CAP, True)
    assert out.steps[-1].event_id == events[tl.STEP_CAP - 1].event_id
    calls = [call(T0 + timedelta(seconds=i)) for i in range(tl.STEP_CAP + 1)]
    assert tl.merge([], calls, {}).truncated
    # 5,000 of one list and one of the other: the merge passes the cap.
    assert tl.merge(events[: tl.STEP_CAP], calls[:1], {}).truncated
    assert not tl.merge(events[: tl.STEP_CAP], [], {}).truncated


def test_the_header_names_the_last_steps_client_and_actor() -> None:
    first = ev(T0, actor=BOB)
    last = call(T0 + timedelta(seconds=5), client="", actor=ALICE)
    out = merged(first, last)
    assert (out.client, out.actor) == ("unknown", ALICE)


def test_a_restricted_row_is_a_redacted_step_and_a_hidden_query_is_empty() -> None:
    steps = merged(
        ev(T0, redacted=True, path="d41d8cd98f00"),
        call(T0 + timedelta(seconds=1), redacted=True),
        call(T0 + timedelta(seconds=2), query="", query_hidden=True),
    ).steps
    assert [s.redacted for s in steps] == [True, True, False]
    assert (steps[2].query, steps[2].query_hidden) == ("", True)


# ---- outcomes -------------------------------------------------------------------------------


def test_a_hook_answer_takes_its_strongest_follow_up() -> None:
    answer = ev(T0, decision="answered", reason="")
    rows = (
        answer,
        ev(T0 + timedelta(seconds=5), follows_event=answer.event_id, follow="followed"),
        ev(T0 + timedelta(seconds=9), follows_event=answer.event_id, follow="worked_around"),
        # An MCP answer's follow-up kind never counts for a hook answer.
        ev(T0 + timedelta(seconds=12), follows_event=answer.event_id, follow="fell_back"),
    )
    got = outcomes(*rows)
    assert got[answer.event_id] == "worked_around"
    # A step that is no answer has no outcome; its follow and target are its own.
    follow_up = next(s for s in merged(*rows).steps if s.follow == "followed")
    assert (follow_up.outcome, follow_up.follows) == ("", answer.event_id)


def test_the_agents_call_of_the_named_op_follows_an_answer_within_its_window() -> None:
    def answered(*calls: tl.CodeCallRow, at: datetime = T0 + timedelta(milliseconds=500)) -> str:
        answer = ev(at, decision="answered", reason="", answer_tool="code.read")
        return outcomes(answer, *calls)[answer.event_id]

    # The window runs from the answer's second, as the report's does: a trace is cut to its
    # second, so one in the answer's second may read before it.
    assert answered(call(T0, op="code.read")) == "followed"
    assert answered(call(T0 + timedelta(seconds=600), op="code.read")) == "followed"
    assert answered(call(T0 - timedelta(seconds=1), op="code.read")) == "none"
    assert answered(call(T0 + timedelta(seconds=601), op="code.read")) == "none"
    assert answered(call(T0 - timedelta(seconds=1), op="code.read"), at=T0) == "none"
    # Another op, a hook's lookup and a worker's pass are no call of the agent's.
    assert answered(call(T0 + timedelta(seconds=3), op="code.symbol")) == "none"
    assert answered(call(T0 + timedelta(seconds=3), op="code.read", origin="hook")) == "none"
    assert answered(call(T0 + timedelta(seconds=3), op="code.read", origin="worker")) == "none"


def test_a_hook_follow_up_outranks_the_servers_follow() -> None:
    answer = ev(T0, decision="answered", reason="", answer_tool="code.read")
    rows = (
        answer,
        call(T0 + timedelta(seconds=2), op="code.read"),
        ev(T0 + timedelta(seconds=4), follows_event=answer.event_id, follow="re_ran"),
    )
    assert outcomes(*rows)[answer.event_id] == "re_ran"


def test_a_code_call_takes_the_strongest_follow_up_naming_its_trace() -> None:
    followed, alone = call(T0), call(T0 + timedelta(seconds=1))
    hooks = call(T0 + timedelta(seconds=2), origin="hook")
    rows = (
        followed,
        alone,
        hooks,
        ev(T0 + timedelta(seconds=3), follows_trace=followed.trace_run_id, follow="followed"),
        ev(T0 + timedelta(seconds=4), follows_trace=followed.trace_run_id, follow="fell_back"),
        ev(T0 + timedelta(seconds=5), follows_trace=hooks.trace_run_id, follow="followed"),
    )
    got = outcomes(*rows)
    # A hook's own lookup has none: its answer's outcome is on the local step.
    assert (got[followed.trace_run_id], got[alone.trace_run_id], got[hooks.trace_run_id]) == (
        "fell_back",
        "none",
        "",
    )
    follows = {s.follows for s in merged(*rows).steps if s.kind == "local"}
    assert follows == {followed.trace_run_id, hooks.trace_run_id}


# ---- the compare ----------------------------------------------------------------------------


def _step(**kw: Any) -> TimelineStep:
    return TimelineStep(
        **{"kind": "local", "ts": T0, "namespace": "ns-a", "repo": "acme/api", **kw}
    )


def test_compare_lists_what_only_one_session_touched_and_marks_its_steps() -> None:
    mine = [
        _step(path="src/a.py"),
        _step(kind="code_call", returned_paths=["src/b.py"], returned_ids=["sym-1"]),
        _step(path="src/b.py"),
        _step(path="4f2a9c", redacted=True),
    ]
    theirs = [
        _step(path="src/b.py"),
        _step(kind="code_call", returned_paths=["src/c.py"], returned_ids=["sym-2"]),
        _step(path="9a8b7c", redacted=True),
    ]
    block, marked = tl.compare(mine, theirs, "sess-2")
    assert block.session_id == "sess-2"
    assert (block.only_here.paths, block.only_here.symbols) == (["src/a.py"], ["sym-1"])
    assert (block.only_there.paths, block.only_there.symbols) == (["src/c.py"], ["sym-2"])
    assert [s.only_here for s in marked] == [True, True, False, False]
    assert not any(s.only_here for s in mine)  # the steps given are left as they were


def test_each_compare_list_holds_200_and_every_step_beyond_it_is_still_marked() -> None:
    mine = [_step(path=f"src/{i:03d}.py") for i in range(250)]
    block, marked = tl.compare(mine, [], "sess-2")
    assert block.only_here.paths == [f"src/{i:03d}.py" for i in range(tl.TOUCHED_CAP)]
    assert all(s.only_here for s in marked)


def test_a_run_window_is_its_span_with_an_hour_on_each_side() -> None:
    window = Window(since=NOW - timedelta(days=30), until=NOW.replace(microsecond=0))
    started = T0 + timedelta(milliseconds=250)
    ended = T0 + timedelta(minutes=10)
    assert tl.run_window(window, started, ended, NOW) == Window(
        since=T0 - timedelta(hours=1), until=ended + timedelta(hours=1)
    )
    # A run that still runs reads to the end of the window.
    assert tl.run_window(window, started, None, NOW).until == window.until
    # A run before the window reads nothing.
    old = tl.run_window(window, NOW - timedelta(days=40), NOW - timedelta(days=39), NOW)
    assert old.since == old.until


# ---- the handler ----------------------------------------------------------------------------


class _Repo:
    """The session statements, answering canned rows per session and keeping what each
    was asked."""

    def __init__(self) -> None:
        self.namespaces: dict[str, list[str]] = {}
        self.events: dict[str, list[tl.HookEventRow]] = {}
        self.calls: dict[str, list[tl.CodeCallRow]] = {}
        self.lane: list[tl.CodeCallRow] = []
        self.asked: list[tuple[str, Any]] = []

    def session(self, sid: str, *rows: tl.HookEventRow | tl.CodeCallRow) -> None:
        self.namespaces[sid] = sorted({r.namespace for r in rows})
        self.events[sid] = sorted(
            (r for r in rows if isinstance(r, tl.HookEventRow)), key=lambda r: r.ts
        )
        self.calls[sid] = sorted(
            (r for r in rows if isinstance(r, tl.CodeCallRow)), key=lambda r: r.ts
        )

    async def session_namespaces(
        self, org: str, sid: str, window: Window, *, readable: list[str] | None
    ) -> list[str]:
        self.asked.append(("namespaces", (sid, window, readable)))
        return self.namespaces.get(sid, [])

    async def session_events(self, q: tl.SessionQuery) -> list[tl.HookEventRow]:
        self.asked.append(("events", q))
        return self.events.get(q.session_id, [])

    async def session_traces(self, q: tl.SessionQuery) -> list[tl.CodeCallRow]:
        self.asked.append(("traces", q))
        return self.calls.get(q.session_id, [])

    async def unattributed_calls(self, org: str, **kw: Any) -> list[tl.CodeCallRow]:
        self.asked.append(("lane", kw))
        return self.lane

    def kinds(self) -> list[str]:
        return [kind for kind, _ in self.asked]


@pytest.fixture
def wired(monkeypatch: pytest.MonkeyPatch) -> Any:
    """Wires the handler to a `_Repo`, the configs and the clock `NOW`; returns the setter
    of the caller's admin namespaces and spellings."""
    monkeypatch.setattr(app, "configured_repos", lambda: CONFIGS)
    monkeypatch.setattr(app, "utc_now", lambda: NOW)
    monkeypatch.setattr(settings, "code_trace_log_enabled", True)
    app._TIMELINE_CACHE.clear()
    repo = _Repo()
    monkeypatch.setattr(app, "CodeRepo", lambda: repo)

    def wire(
        *, admin: set[str], own: list[str] | Exception, readable: frozenset[str] = READABLE
    ) -> _Repo:
        async def code_reach(org: str) -> CodeReach:
            return CodeReach(readable=readable, admin=frozenset(admin))

        async def spellings(org: str) -> list[str]:
            if isinstance(own, Exception):
                raise own
            return own

        monkeypatch.setattr(app, "code_reach", code_reach)
        monkeypatch.setattr(app, "own_actor_spellings", spellings)
        return repo

    return wire


def ask(**kw: Any) -> CodeSessionTimelineOutput:
    """One request, with its own degradations and work bag."""

    async def run() -> CodeSessionTimelineOutput:
        degradations.begin()
        request_work.begin()
        return await app.handle_code_session_timeline(CodeSessionTimelineInput(org=ORG, **kw))

    return asyncio.run(run())


def _ids(steps: list[TimelineStep]) -> list[str]:
    return [s.event_id or s.trace_run_id for s in steps]


def test_the_callers_own_session_reads_every_namespace_it_has_rows_on(wired: Any) -> None:
    repo = wired(admin=set(), own=[ALICE])
    rows = (call(T0, namespace="ns-b"), ev(T0 + timedelta(seconds=1)))
    repo.session("s1", *rows)
    out = ask(session_id="s1")
    namespaces, events = repo.asked[0][1], repo.asked[1][1]
    assert namespaces[2] == sorted(READABLE)  # the readable list is bound
    assert (events.namespaces, events.admin_ns, events.own) == (("ns-a", "ns-b"), (), (ALICE,))
    assert (out.session_id, out.actor, out.own, out.client) == ("s1", ALICE, True, "claude-code")
    assert [s.repo for s in out.steps] == ["acme/web", "acme/api"]
    assert (out.first_ts, out.last_ts) == (T0, T0 + timedelta(seconds=1))
    assert (out.total_steps, out.truncated, out.next_cursor, out.empty_reason) == (2, False, "", "")


def test_a_session_the_caller_sees_no_row_of_answers_as_missing(
    wired: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = wired(admin={"ns-a"}, own=[])
    repo.session("theirs", ev(T0, namespace="ns-b", actor=BOB))
    # On a namespace it does not maintain, with no spelling of its own: nothing is read.
    out = ask(session_id="theirs")
    assert (out.empty_reason, out.steps, out.session_id) == ("no_such_session", [], "theirs")
    assert repo.kinds() == ["namespaces"]
    # Rows on a namespace it cannot read are none of its own.
    repo.namespaces["elsewhere"] = ["ns-z"]
    assert ask(session_id="elsewhere").empty_reason == "no_such_session"
    # A maintained namespace whose statements return nothing visible: missing too.
    repo.namespaces["quiet"] = ["ns-a"]
    assert ask(session_id="quiet").empty_reason == "no_such_session"
    assert repo.kinds()[-2:] == ["events", "traces"]
    monkeypatch.setattr(settings, "code_trace_log_enabled", False)
    assert ask(session_id="nothing").empty_reason == "trace_log_off"


# Over MAX_SCOPE_NAMESPACES: more names than one parameter holds.
MANY = frozenset(f"n{i:04d}" for i in range(1001))


def test_an_org_wide_reader_finds_the_session_namespaces_org_wide(wired: Any) -> None:
    repo = wired(admin=set(), own=[ALICE], readable=MANY | READABLE)
    repo.session("s1", ev(T0))
    ask(session_id="s1")
    assert repo.asked[0][1][2] is None
    # The lane binds the session's own namespaces in place of every readable one.
    lane = repo.asked[-1][1]
    assert (lane["namespaces"], lane["admin_ns"]) == (["ns-a"], [])


def test_a_maintainer_of_too_many_namespaces_reads_the_lane_on_the_sessions_own(
    wired: Any,
) -> None:
    repo = wired(admin=set(MANY | {"ns-a"}), own=[BOB], readable=MANY | READABLE)
    repo.session("s1", ev(T0))
    ask(session_id="s1")
    lane = repo.asked[-1][1]
    assert lane["actors"] == [ALICE]
    assert lane["namespaces"] == lane["admin_ns"] == ["ns-a"]


def test_a_rebuilt_timeline_splits_its_pages_at_the_same_steps(wired: Any) -> None:
    repo = wired(admin={"ns-a"}, own=[])
    second = T0 + timedelta(seconds=7)
    rows = (
        ev(T0),
        ev(second + timedelta(milliseconds=300)),
        call(second, trace_run_id="t-1"),
        ev(second + timedelta(milliseconds=20)),
        call(second + timedelta(seconds=1)),
    )
    repo.session("s1", *rows)
    whole = _ids(ask(session_id="s1", limit=500).steps)
    # The page edge falls inside one second, between its call and its events.
    first = ask(session_id="s1", limit=2)
    app._TIMELINE_CACHE.clear()
    second_page = ask(session_id="s1", limit=2, cursor=first.next_cursor)
    app._TIMELINE_CACHE.clear()
    third = ask(session_id="s1", limit=2, cursor=second_page.next_cursor)
    assert _ids(first.steps) + _ids(second_page.steps) + _ids(third.steps) == whole
    assert (first.total_steps, third.next_cursor) == (5, "")
    assert whole[1] == "t-1"


def test_later_pages_read_the_window_of_page_1_and_page_2_is_cut_from_the_cache(
    wired: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = wired(admin={"ns-a"}, own=[])
    repo.session("s1", *(ev(T0 + timedelta(seconds=i)) for i in range(3)))
    first = ask(session_id="s1", limit=2)
    reads = len(repo.asked)
    until = NOW.replace(microsecond=0)
    assert repo.asked[0][1][1] == Window(since=until - timedelta(hours=720), until=until)
    monkeypatch.setattr(app, "utc_now", lambda: NOW + timedelta(minutes=5))
    second = ask(session_id="s1", limit=2, cursor=first.next_cursor)
    assert len(repo.asked) == reads  # a cache hit runs none of the session's statements
    assert len(second.steps) == 1 and not second.next_cursor
    app._TIMELINE_CACHE.clear()
    ask(session_id="s1", limit=2, cursor=first.next_cursor)
    assert repo.asked[reads][1][1].until == until  # rebuilt over page 1's window


def test_a_cursor_of_other_filters_or_none_at_all_is_refused_before_any_read(wired: Any) -> None:
    repo = wired(admin={"ns-a"}, own=[])
    repo.session("s1", *(ev(T0 + timedelta(seconds=i)) for i in range(3)))
    first = ask(session_id="s1", limit=2)
    reads = len(repo.asked)
    with pytest.raises(CursorFiltersChangedError):
        ask(session_id="s1", limit=2, since_hours=24, cursor=first.next_cursor)
    with pytest.raises(CursorInvalidError):
        ask(session_id="s1", cursor="@@@")
    assert len(repo.asked) == reads


def test_the_lane_holds_the_callers_unattributed_calls_beside_its_own_session(
    wired: Any,
) -> None:
    repo = wired(admin={"ns-b"}, own=[ALICE, "user:alice@acme"])
    repo.session("s1", ev(T0), call(T0 + timedelta(seconds=30)))
    stray = call(T0 + timedelta(seconds=10), namespace="ns-b")
    repo.lane = [stray]
    out = ask(session_id="s1")
    lane = dict(repo.asked[-1][1])
    assert lane == {
        "first": T0,
        "last": T0 + timedelta(seconds=30),
        "namespaces": sorted(READABLE),
        "actors": [ALICE, "user:alice@acme"],
        "admin_ns": ["ns-b"],
        "own": [ALICE, "user:alice@acme"],
    }
    assert _ids(out.unattributed) == [stray.trace_run_id]
    assert out.unattributed[0].repo == "acme/web" and out.unattributed[0].outcome == ""
    assert stray.trace_run_id not in _ids(out.steps)  # never merged
    assert out.total_steps == 2


def test_a_maintainer_sees_the_session_persons_unattributed_calls_where_it_maintains(
    wired: Any,
) -> None:
    repo = wired(admin={"ns-a"}, own=[BOB])
    repo.session("s1", ev(T0))
    out = ask(session_id="s1")
    lane = repo.asked[-1][1]
    assert (lane["actors"], lane["namespaces"], lane["admin_ns"]) == ([ALICE], ["ns-a"], ["ns-a"])
    assert (out.own, out.actor) == (False, ALICE)


def test_compare_with_a_session_the_caller_sees_marks_only_here(wired: Any) -> None:
    repo = wired(admin={"ns-a"}, own=[])
    repo.session("s1", ev(T0, path="src/a.py"), ev(T0 + timedelta(seconds=1), path="src/b.py"))
    repo.session("s2", ev(T0, path="src/b.py", actor=BOB))
    out = ask(session_id="s1", compare_with="s2")
    assert out.compare is not None
    assert (out.compare.session_id, out.compare.only_here.paths) == ("s2", ["src/a.py"])
    assert [s.only_here for s in out.steps] == [True, False]
    # The other session is read with the same caller's visibility.
    compared = [q for kind, q in repo.asked if kind == "events" and q.session_id == "s2"]
    assert compared[0].admin_ns == ("ns-a",)


def test_the_compared_session_and_the_lane_are_read_together(
    wired: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = wired(admin={"ns-a"}, own=[])
    repo.session("s1", ev(T0, path="src/a.py"))
    repo.session("s2", ev(T0, path="src/b.py", actor=BOB))
    lane_asked = asyncio.Event()
    events, lane = repo.session_events, repo.unattributed_calls

    async def after_the_lane(q: tl.SessionQuery) -> list[tl.HookEventRow]:
        if q.session_id == "s2":
            # Read one after the other, the lane would start only once this returned.
            await asyncio.wait_for(lane_asked.wait(), 5)
        return await events(q)

    async def the_lane(org: str, **kw: Any) -> list[tl.CodeCallRow]:
        lane_asked.set()
        return await lane(org, **kw)

    monkeypatch.setattr(repo, "session_events", after_the_lane)
    monkeypatch.setattr(repo, "unattributed_calls", the_lane)
    out = ask(session_id="s1", compare_with="s2")
    assert out.compare is not None and out.compare.only_here.paths == ["src/a.py"]


def test_a_compared_session_the_caller_sees_nothing_of_gives_no_compare(wired: Any) -> None:
    repo = wired(admin={"ns-a"}, own=[])
    repo.session("s1", ev(T0))
    repo.session("hidden", ev(T0, namespace="ns-b", actor=BOB))
    out = ask(session_id="s1", compare_with="hidden")
    assert out.compare is None and not any(s.only_here for s in out.steps)


def test_an_unread_spelling_is_a_fault_not_an_empty_timeline(wired: Any) -> None:
    wired(admin=set(), own=RuntimeError("directory down"))
    with pytest.raises(RuntimeError, match="directory down"):
        ask(session_id="s1")


def test_a_degraded_answer_is_not_cached(wired: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = wired(admin={"ns-a"}, own=[])
    repo.session("s1", ev(T0))

    async def unverified(org: str) -> CodeReach:
        degradations.partial("identity", "code_reach_unverified")
        return CodeReach(readable=READABLE, admin=frozenset({"ns-a"}))

    monkeypatch.setattr(app, "code_reach", unverified)
    ask(session_id="s1")
    reads = len(repo.asked)
    ask(session_id="s1")
    assert len(repo.asked) == 2 * reads  # the second request reads every statement again


@pytest.mark.parametrize(
    "body",
    [
        {},
        {"session_id": "s1", "run_id": "r1"},
        # An SDK Agent's body when the caller names neither: '-' in both.
        {"session_id": "-", "run_id": "-"},
        {"session_id": "-"},
    ],
)
def test_the_handler_refuses_neither_or_both_of_session_and_run_before_any_read(
    wired: Any, body: dict[str, Any]
) -> None:
    """The model takes a body that names neither a session nor a run, or both, so the
    transport's gates answer a caller they refuse before this rule does; the handler
    refuses it. Fails when the rule is a model's again, or when a statement runs first."""
    repo = wired(admin={"ns-a"}, own=[ALICE])
    CodeSessionTimelineInput(org=ORG, **body)
    with pytest.raises(
        RequestInvalid, match=r"give exactly one of session_id and run_id \('-' names neither\)"
    ):
        ask(**body)
    assert repo.asked == []


@pytest.mark.parametrize(
    ("body", "names"),
    [
        ({"session_id": "s1\n"}, "session_id must be"),
        ({"session_id": "s1", "compare_with": "a b"}, "compare_with must be"),
        ({"session_id": "s1", "compare_with": "-"}, "compare_with '-' marks rows of no session"),
        ({"session_id": "s1", "compare_with": "s1"}, "names the session itself"),
        ({"session_id": "s1", "client": "vim"}, "client must be one of"),
        ({"session_id": "s1", "since_hours": 4321}, "since_hours"),
        ({"session_id": "s1", "limit": 501}, "limit"),
    ],
)
def test_the_input_refuses_what_names_no_one_session(body: dict[str, Any], names: str) -> None:
    with pytest.raises(ValidationError, match=names):
        CodeSessionTimelineInput(**body)


@pytest.mark.parametrize(
    ("body", "target"),
    [
        ({"session_id": "abc", "run_id": "-"}, ("abc", "")),
        ({"session_id": "-", "run_id": "r1"}, ("", "r1")),
    ],
)
def test_the_sdks_dash_in_the_target_left_out_names_none(
    body: dict[str, Any], target: tuple[str, str]
) -> None:
    """An SDK Agent stamps '-' on session_id and run_id and merges the caller's body over
    them, so the target the caller left out arrives as '-'. Fails when '-' counts as given:
    every SDK and `loom call` request is then refused as naming both."""
    got = CodeSessionTimelineInput(**body)
    assert (got.session_id, got.run_id) == target
