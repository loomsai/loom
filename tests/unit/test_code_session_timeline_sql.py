"""The session timeline's statements (`code.session_timeline`) on clickhouse-local over the
real table definitions: which namespaces a session is found on, which of its rows a caller
sees, the unattributed lane's bounds, and who reads a call's query text."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest

from server.code.domain.agent_use import Window
from server.code.domain.session_timeline import LANE_CAP, SessionQuery
from server.code.store.index import CodeRepo
from server.code.store.index import agent_use as store
from server.core.datetimes import utc_now
from tests.unit.clickhouse_local import CLICKHOUSE
from tests.unit.test_code_agent_use_sql import _Recorded, event, trace

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse not installed")

ORG = "o"
T0 = (utc_now() - timedelta(days=2)).replace(microsecond=0)
WINDOW = Window(since=T0 - timedelta(hours=1), until=T0 + timedelta(hours=1))
# alice's own rows, and everyone's on ns-b, which the caller maintains.
SEEN = SessionQuery(
    org=ORG,
    session_id="s1",
    window=WINDOW,
    namespaces=("ns-a", "ns-b"),
    admin_ns=("ns-b",),
    own=("alice",),
    client="",
)


@pytest.fixture
def ch(tmp_path: Any) -> _Recorded:
    return _Recorded(tmp_path)


def _read(coro: Any) -> Any:
    return asyncio.run(coro)


def _repo(ch: _Recorded) -> CodeRepo:
    return CodeRepo(ch)  # type: ignore[arg-type]


@needs_clickhouse
def test_a_session_is_found_on_each_namespace_it_has_rows_on_in_the_window(
    ch: _Recorded,
) -> None:
    ch.load(
        "code_hook_events",
        [
            event(T0),
            event(T0, namespace="ns-a-rel", session_id="s2"),
            event(WINDOW.until, namespace="ns-c"),
        ],
    )
    ch.load(
        "code_search_trace",
        [
            trace(T0, namespace="ns-b"),
            trace(T0, namespace="ns-a"),
            trace(WINDOW.since - timedelta(seconds=1), namespace="ns-d"),
        ],
    )
    repo = _repo(ch)
    org_wide = _read(repo.session_namespaces(ORG, "s1", WINDOW, readable=None))
    assert sorted(org_wide) == ["ns-a", "ns-b"]
    scoped = _read(repo.session_namespaces(ORG, "s1", WINDOW, readable=["ns-b", "ns-c"]))
    assert scoped == ["ns-b"]


@needs_clickhouse
def test_a_sessions_events_are_those_the_caller_sees_once_each_in_time_order(
    ch: _Recorded,
) -> None:
    rows = [
        event(
            T0 + timedelta(seconds=2, milliseconds=250),
            decision="ran_locally",
            reason="targeted_span",
            start_line=10,
            end_line=40,
            follow="re_ran",
            follows_event="e" * 20,
            answer_op="code.read",
            trace_run_id="t-answer",
        ),
        event(T0, namespace="ns-b", actor="bob"),
        # Another person's row on a namespace the caller does not maintain.
        event(T0 + timedelta(seconds=1), actor="bob"),
        event(T0 + timedelta(seconds=3), client="codex"),
        event(T0 + timedelta(seconds=4), session_id="s2"),
    ]
    ch.load("code_hook_events", rows)
    ch.load("code_hook_events", rows[:2])  # a re-posted batch, another part
    got = _read(_repo(ch).session_events(SEEN))
    assert [(r.namespace, r.actor, r.client) for r in got] == [
        ("ns-b", "bob", "claude-code"),
        ("ns-a", "alice", "claude-code"),
        ("ns-a", "alice", "codex"),
    ]
    step = got[1]
    assert (step.event_id, step.decision, step.reason) == (
        rows[0]["event_id"],
        "ran_locally",
        "targeted_span",
    )
    assert (step.start_line, step.end_line, step.follow, step.follows_event) == (
        10,
        40,
        "re_ran",
        "e" * 20,
    )
    assert (step.answer_op, step.trace_run_id, step.redacted) == ("code.read", "t-answer", False)
    assert step.ts == T0 + timedelta(seconds=2, milliseconds=250)
    codex = _read(_repo(ch).session_events(replace(SEEN, client="codex")))
    assert [r.client for r in codex] == ["codex"]
    # Nothing maintained and no spelling of its own: nothing at all.
    assert _read(_repo(ch).session_events(replace(SEEN, admin_ns=(), own=()))) == []


@needs_clickhouse
def test_a_sessions_calls_are_those_the_caller_sees_with_their_first_ten_results(
    ch: _Recorded,
) -> None:
    ch.load(
        "code_search_trace",
        [
            trace(
                T0,
                trace_run_id="t-1",
                query="where is auth",
                returned_paths=[f"src/{i:02d}.py" for i in range(12)],
                returned_ids=[f"sym-{i:02d}" for i in range(12)],
                result_count=12,
            ),
            trace(T0, trace_run_id="t-2", namespace="ns-b", actor="bob", query="theirs"),
            trace(T0 + timedelta(seconds=1), trace_run_id="t-3", actor="bob", query="hidden"),
            # A refused call is a step, and a call that names no client is `unknown`'s.
            trace(
                T0 + timedelta(seconds=2), trace_run_id="t-4", client="", route="validation_failed"
            ),
            trace(T0 + timedelta(seconds=3), trace_run_id="t-5", session_id="s2"),
            trace(WINDOW.until, trace_run_id="t-6"),
        ],
    )
    got = _read(_repo(ch).session_traces(SEEN))
    assert [(r.trace_run_id, r.query, r.query_hidden, r.client) for r in got] == [
        ("t-1", "where is auth", False, "claude-code"),
        ("t-2", "theirs", False, "claude-code"),
        ("t-4", "", False, "unknown"),
    ]
    assert got[0].returned_paths == tuple(f"src/{i:02d}.py" for i in range(10))
    assert got[0].returned_ids == tuple(f"sym-{i:02d}" for i in range(10))
    assert (got[0].result_count, got[2].route) == (12, "validation_failed")
    unknown = _read(_repo(ch).session_traces(replace(SEEN, client="unknown")))
    assert [r.trace_run_id for r in unknown] == ["t-4"]


@needs_clickhouse
def test_the_lane_reads_the_actors_calls_that_named_no_session_in_the_span(
    ch: _Recorded,
) -> None:
    first, last = T0, T0 + timedelta(seconds=60)
    ch.load(
        "code_search_trace",
        [
            trace(first, session_id="-", trace_run_id="t-1"),
            trace(
                first + timedelta(seconds=10), session_id="-", namespace="ns-b", trace_run_id="t-b"
            ),
            trace(last, session_id="-", trace_run_id="t-2"),
            trace(first - timedelta(seconds=1), session_id="-", trace_run_id="t-before"),
            trace(last + timedelta(seconds=1), session_id="-", trace_run_id="t-after"),
            trace(first + timedelta(seconds=5), trace_run_id="t-session"),
            trace(first + timedelta(seconds=5), session_id="-", actor="bob", trace_run_id="t-bob"),
            trace(
                first + timedelta(seconds=5),
                session_id="-",
                client="dashboard",
                trace_run_id="t-ui",
            ),
            trace(
                first + timedelta(seconds=5), session_id="-", namespace="ns-c", trace_run_id="t-c"
            ),
        ],
    )

    def lane(**kw: Any) -> list[str]:
        rows = _read(
            _repo(ch).unattributed_calls(
                ORG,
                first=first,
                # A step's milliseconds: the lane keeps the calls of its last second.
                last=last + timedelta(milliseconds=400),
                namespaces=["ns-a", "ns-b"],
                actors=["alice"],
                **kw,
            )
        )
        return [r.trace_run_id for r in rows]

    assert lane(admin_ns=[], own=["alice"]) == ["t-1", "t-b", "t-2"]
    # A maintainer reads another person's lane only where it maintains.
    assert lane(admin_ns=["ns-b"], own=["carol"]) == ["t-b"]


@needs_clickhouse
def test_the_lane_reads_the_first_200_calls(ch: _Recorded) -> None:
    calls = [
        trace(T0 + timedelta(seconds=i), session_id="-", trace_run_id=f"t-{i:03d}")
        for i in range(LANE_CAP + 1)
    ]
    ch.load("code_search_trace", calls)
    rows = _read(
        _repo(ch).unattributed_calls(
            ORG,
            first=T0,
            last=T0 + timedelta(seconds=LANE_CAP),
            namespaces=["ns-a"],
            actors=["alice"],
            admin_ns=[],
            own=["alice"],
        )
    )
    assert [r.trace_run_id for r in rows] == [c["trace_run_id"] for c in calls[:LANE_CAP]]


@needs_clickhouse
def test_a_calls_query_text_is_read_only_by_its_author_and_the_namespaces_maintainers(
    ch: _Recorded,
) -> None:
    ch.load(
        "code_search_trace",
        [
            trace(T0, trace_run_id="t-1", query="mine"),
            trace(T0, trace_run_id="t-2", actor="bob", query="bob on ns-a"),
            trace(T0, trace_run_id="t-3", actor="bob", namespace="ns-b", query="bob on ns-b"),
            trace(T0, trace_run_id="t-4", actor="bob", query=""),
        ],
    )
    # Without the statements' own row predicate: the columns alone keep the text.
    sql = (
        f"SELECT {store._CALL_COLUMNS} FROM loom.code_search_trace "
        "WHERE org = {org:String} ORDER BY trace_run_id"
    )
    rows = _read(ch.query_all(sql, {"org": ORG, "own": ["alice"], "admin_ns": ["ns-b"]}))
    assert {r["trace_run_id"]: (r["query_shown"], r["query_hidden"]) for r in rows} == {
        "t-1": ("mine", 0),
        "t-2": ("", 1),
        "t-3": ("bob on ns-b", 0),
        "t-4": ("", 0),
    }
