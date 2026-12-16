"""The adoption report's statements (`code.agent_use`) on clickhouse-local over the real
table definitions: planted hook events, code traces and outcome rows, read back through
`CodeRepo`, so every rule the report states is the SQL's."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.code.domain.agent_use import ReportQuery, Window, report_window
from server.code.domain.clients import REPORT_CLIENTS
from server.code.store.index import CodeRepo
from server.code.store.index import agent_use as store
from server.core.datetimes import utc_now
from tests.unit.clickhouse_local import CLICKHOUSE, KeptCH, ddl

needs_clickhouse = pytest.mark.skipif(CLICKHOUSE is None, reason="clickhouse not installed")

ORG = "o"
# ns-a and ns-a-rel are branches of acme/api; ns-b is acme/web.
NAMESPACES = ("ns-a", "ns-a-rel", "ns-b")
LABELS = ("acme/api", "acme/api", "acme/web")
WINDOW = report_window(utc_now(), 28)
# A whole second in the window's last week, so a trace's second is the event's.
T0 = (WINDOW.until - timedelta(days=2)).replace(second=0)
_SEQ = iter(range(1, 10**6))


def _week(ts: datetime) -> str:
    return (ts.date() - timedelta(days=ts.weekday())).isoformat()


def _iso(ts: datetime) -> str:
    return ts.strftime("%Y-%m-%d %H:%M:%S.") + f"{ts.microsecond // 1000:03d}"


def event(ts: datetime, **kw: Any) -> dict[str, Any]:
    row = {
        "ts": _iso(ts),
        "org": ORG,
        "namespace": "ns-a",
        "session_id": "s1",
        "client": "claude-code",
        "actor": "alice",
        "event_id": f"{next(_SEQ):020d}",
        "tool": "Read",
        "path": "src/a.py",
        "decision": "answered",
        "reason": "",
        "tokens": 0,
        "answer_tokens": 0,
        "answer_tool": "",
        "follows_event": "",
        "follows_trace": "",
        "follow": "none",
        "redacted": 0,
    }
    return row | kw


def trace(ts: datetime, **kw: Any) -> dict[str, Any]:
    row = {
        "ts": ts.strftime("%Y-%m-%d %H:%M:%S"),
        "org": ORG,
        "namespace": "ns-a",
        "op": "code.search",
        "route": "hybrid",
        "trace_run_id": f"t{next(_SEQ)}",
        "consumer": "claude-code",
        "abstain": 0,
        "session_id": "s1",
        "client": "claude-code",
        "actor": "alice",
        "origin": "tool",
    }
    return row | kw


def outcome(ts: datetime, **kw: Any) -> dict[str, Any]:
    row = {
        "ts": ts.strftime("%Y-%m-%d %H:%M:%S"),
        "org": ORG,
        "namespace": "ns-a",
        "trace_run_id": "t-old",
        "action": "shunt_hit",
        "targets": ["src/a.py"],
    }
    return row | kw


class _Recorded(KeptCH):
    """A KeptCH that keeps each read's statement and settings."""

    def __init__(self, path: Path) -> None:
        super().__init__(
            path, ddl("code_hook_events"), ddl("code_search_trace"), ddl("code_search_outcome")
        )
        self.reads: list[tuple[str, dict[str, Any]]] = []

    async def query_all(
        self, sql: str, params: dict[str, Any] | None = None, *, settings: Any = None
    ) -> list[Any]:
        self.reads.append((sql, dict(settings or {})))
        return await super().query_all(sql, params, settings=settings)

    def load(self, table: str, rows: list[dict[str, Any]]) -> None:
        """One insert of `rows`, one part: a second load of the same rows is a duplicate
        only FINAL folds."""
        cols = ", ".join(rows[0])
        data = "\n".join(json.dumps(r) for r in rows)
        asyncio.run(
            self.execute(
                f"INSERT INTO loom.{table} ({cols}) SELECT {cols} FROM format(JSONEachRow, $${data}$$)"
            )
        )


@pytest.fixture
def ch(tmp_path: Path) -> _Recorded:
    return _Recorded(tmp_path)


def _q(
    namespaces: tuple[str, ...] = NAMESPACES,
    *,
    clients: tuple[str, ...] = REPORT_CLIENTS,
    window: Window = WINDOW,
) -> ReportQuery:
    labels = dict(zip(NAMESPACES, LABELS, strict=True))
    return ReportQuery(
        org=ORG,
        namespaces=namespaces,
        repos=tuple(labels[ns] for ns in namespaces),
        clients=clients,
        window=window,
    )


def _read(coro: Any) -> Any:
    return asyncio.run(coro)


@needs_clickhouse
def test_funnel_counts_each_decision_and_reason_once(ch: _Recorded) -> None:
    rows = [
        event(T0, decision="answered", tokens=900),
        event(T0 + timedelta(seconds=1), decision="ran_locally", reason="not_indexed", tokens=50),
        event(T0 + timedelta(seconds=2), decision="ran_locally", reason="not_indexed", tokens=70),
        event(T0 + timedelta(seconds=3), decision="no_full_answer", reason="index_partial"),
        event(T0 + timedelta(seconds=4), namespace="ns-b", client="codex"),
        # Before the window and after it: not counted.
        event(WINDOW.since - timedelta(seconds=1)),
        event(WINDOW.until),
    ]
    ch.load("code_hook_events", rows)
    ch.load("code_hook_events", rows[:2])  # a re-posted batch, another part
    got = _read(CodeRepo(ch).funnel_rows(_q()))  # type: ignore[arg-type]
    by = {(r.repo, r.client, r.decision, r.reason): (r.events, r.tokens) for r in got}
    assert by == {
        ("acme/api", "claude-code", "answered", ""): (1, 900),
        ("acme/api", "claude-code", "ran_locally", "not_indexed"): (2, 120),
        ("acme/api", "claude-code", "no_full_answer", "index_partial"): (1, 0),
        ("acme/web", "codex", "answered", ""): (1, 0),
    }
    assert {str(r.week) for r in got} == {_week(T0)}
    first = min(r.first_ts for r in got)
    assert first.replace(tzinfo=UTC) == T0.replace(tzinfo=UTC)


@needs_clickhouse
def test_funnel_reads_only_the_clients_asked_for(ch: _Recorded) -> None:
    ch.load("code_hook_events", [event(T0), event(T0, client="codex", session_id="s2")])
    got = _read(CodeRepo(ch).funnel_rows(_q(clients=("codex",))))  # type: ignore[arg-type]
    assert [(r.client, r.events) for r in got] == [("codex", 1)]


def _outcomes(ch: _Recorded) -> dict[tuple[str, int], tuple[int, int, int]]:
    got = _read(CodeRepo(ch).answer_outcome_rows(_q()))  # type: ignore[arg-type]
    return {(g.tool, g.outcome_level): (g.answers, g.answer_tokens, g.floored_gain) for g in got}


@needs_clickhouse
def test_a_call_of_the_named_op_within_600_s_follows_the_answer(ch: _Recorded) -> None:
    t1 = T0 + timedelta(minutes=30)
    ch.load(
        "code_hook_events",
        [
            event(T0, event_id="a" * 20, answer_tool="code.read", tool="Read"),
            event(t1, event_id="b" * 20, answer_tool="code.read", tool="Grep", session_id="s2"),
        ],
    )
    ch.load(
        "code_search_trace",
        [
            trace(T0 + timedelta(seconds=600), op="code.read"),
            trace(t1 + timedelta(seconds=601), op="code.read", session_id="s2"),
        ],
    )
    assert _outcomes(ch) == {("Read", 1): (1, 0, 0), ("Grep", 0): (1, 0, 0)}


@needs_clickhouse
def test_the_server_follow_reads_only_answer_ops_of_the_same_session(ch: _Recorded) -> None:
    ch.load(
        "code_hook_events",
        [
            # An op no answer may name: never followed by the server.
            event(T0, answer_tool="code.diagram", tool="Read"),
            event(T0, answer_tool="code.symbol", tool="Grep", session_id="s2"),
        ],
    )
    ch.load(
        "code_search_trace",
        [
            trace(T0 + timedelta(seconds=5), op="code.diagram"),
            # Another session's call, a hook's own lookup and a worker's: none follow.
            trace(T0 + timedelta(seconds=5), op="code.symbol", session_id="s9"),
            trace(T0 + timedelta(seconds=5), op="code.symbol", session_id="s2", origin="hook"),
            trace(T0 + timedelta(seconds=5), op="code.symbol", session_id="s2", origin="worker"),
        ],
    )
    assert _outcomes(ch) == {("Read", 0): (1, 0, 0), ("Grep", 0): (1, 0, 0)}


@needs_clickhouse
def test_a_hook_follow_outranks_the_server_follow(ch: _Recorded) -> None:
    answer = "c" * 20
    ch.load(
        "code_hook_events",
        [
            event(T0, event_id=answer, answer_tool="code.read", answer_tokens=40),
            event(
                T0 + timedelta(seconds=30),
                decision="observed",
                reason="tool_follow",
                follows_event=answer,
                follow="followed",
            ),
            event(
                T0 + timedelta(seconds=60),
                decision="ran_locally",
                reason="repeat_allowed",
                follows_event=answer,
                follow="re_ran",
                tokens=500,
            ),
        ],
    )
    ch.load("code_search_trace", [trace(T0 + timedelta(seconds=10), op="code.read")])
    assert _outcomes(ch) == {("Read", 3): (1, 40, 0)}


@needs_clickhouse
def test_the_gain_is_floored_per_answer_and_counts_followed_reads(ch: _Recorded) -> None:
    a, b, c = "d" * 20, "e" * 20, "f" * 20
    ch.load(
        "code_hook_events",
        [
            # replaced 1000, answer 100, then a followed read of 200.
            event(T0, event_id=a, tokens=1000, answer_tokens=100),
            event(
                T0 + timedelta(seconds=5),
                follows_event=a,
                follow="followed",
                tokens=200,
                decision="ran_locally",
                reason="under_max_lines",
            ),
            # replaced 100, answer 300: floored at 0 on its own, not netted against a.
            event(T0 + timedelta(seconds=1), event_id=b, tokens=100, answer_tokens=300),
            # replaced 50, answer 10; a fell_back follow-up (an MCP answer's) is not read
            # as one of a hook answer's.
            event(T0 + timedelta(seconds=2), event_id=c, tokens=50, answer_tokens=10),
            event(
                T0 + timedelta(seconds=6),
                follows_event=c,
                follow="fell_back",
                tokens=999,
                decision="ran_locally",
                reason="under_max_lines",
            ),
        ],
    )
    assert _outcomes(ch) == {
        ("Read", 1): (1, 100, 700),
        ("Read", 0): (2, 310, 40),
    }


@needs_clickhouse
def test_follow_tokens_leave_out_a_re_run(ch: _Recorded) -> None:
    a = "g" * 20
    ch.load(
        "code_hook_events",
        [
            event(T0, event_id=a, tokens=1000, answer_tokens=100),
            event(
                T0 + timedelta(seconds=5),
                follows_event=a,
                follow="worked_around",
                tokens=300,
                decision="ran_locally",
                reason="under_max_lines",
            ),
            event(
                T0 + timedelta(seconds=9),
                follows_event=a,
                follow="re_ran",
                tokens=800,
                decision="ran_locally",
                reason="repeat_allowed",
            ),
        ],
    )
    # 1000 - 100 - 300: the re-run's 800 is not a follow-up read.
    assert _outcomes(ch) == {("Read", 3): (1, 100, 600)}


@needs_clickhouse
def test_top_paths_leave_out_redacted_rows_and_rank_by_undone(ch: _Recorded) -> None:
    rows = []
    for path, undo, n in (("src/x.py", "re_ran", 1), ("src/y.py", "worked_around", 3)):
        for _ in range(n):
            eid = f"{next(_SEQ):020d}"
            rows += [
                event(T0, event_id=eid, path=path),
                event(
                    T0 + timedelta(seconds=3),
                    follows_event=eid,
                    follow=undo,
                    decision="ran_locally",
                    reason="under_max_lines",
                    path=path,
                ),
            ]
    secret = f"{next(_SEQ):020d}"
    rows += [
        event(T0, event_id=secret, path="d1g3st", redacted=1),
        event(
            T0 + timedelta(seconds=3),
            follows_event=secret,
            follow="re_ran",
            decision="ran_locally",
            reason="repeat_allowed",
        ),
        event(T0, path="src/fine.py"),  # answered, never undone: not listed
    ]
    ch.load("code_hook_events", rows)
    got = _read(CodeRepo(ch).top_answer_paths(_q()))  # type: ignore[arg-type]
    assert [(p.path, p.answers, p.re_ran, p.worked_around) for p in got] == [
        ("src/y.py", 3, 0, 3),
        ("src/x.py", 1, 1, 0),
    ]


@needs_clickhouse
def test_direct_calls_count_agents_own_calls_with_exact_client_totals(ch: _Recorded) -> None:
    ch.load(
        "code_search_trace",
        [
            trace(T0, op="code.rename_plan"),
            trace(T0, op="code.diagram", namespace="ns-b"),
            trace(T0, op="code.read", route="prefix_bundle", abstain=1, session_id="-"),
            trace(T0, op="code.read", route="range"),
            # The same session in both repositories: one session in the client's total.
            trace(T0, op="code.search", namespace="ns-a-rel"),
            # Not an agent's own call: a hook's lookup, a worker's, a refused call, a
            # benchmark, a call from before calls named their client.
            trace(T0, origin="hook"),
            trace(T0, origin="worker"),
            trace(T0, route="validation_failed"),
            trace(T0, consumer="loom-Bench-runner"),
            trace(T0, client=""),
        ],
    )
    got = _read(CodeRepo(ch).direct_call_rows(_q()))  # type: ignore[arg-type]
    by = {(d.repo, d.client): d for d in got}
    api, web, total = (
        by[("acme/api", "claude-code")],
        by[("acme/web", "claude-code")],
        by[("", "claude-code")],
    )
    assert (api.calls, api.abstained, api.unattributed, api.sessions) == (4, 1, 1, 1)
    assert api.new_ops == (1, 0, 1)
    assert (web.calls, web.sessions, web.new_ops) == (1, 1, (0, 1, 0))
    assert (total.calls, total.sessions) == (5, 1)
    assert len(got) == 3


@needs_clickhouse
def test_a_key_with_only_a_workers_traces_has_no_direct_calls_row(ch: _Recorded) -> None:
    # A worker pass names no client, so its trace is stamped `sdk`, a client the report counts.
    ch.load("code_search_trace", [trace(T0, origin="worker", client="sdk", namespace="ns-b")])
    got = _read(CodeRepo(ch).direct_call_rows(_q()))  # type: ignore[arg-type]
    assert [(d.repo, d.client) for d in got] == []


@needs_clickhouse
def test_an_mcp_answer_is_credited_to_its_first_follow_up(ch: _Recorded) -> None:
    ch.load(
        "code_hook_events",
        [
            event(
                T0 + timedelta(seconds=9),
                namespace="ns-b",
                follows_trace="t1",
                follow="followed",
                decision="ran_locally",
                reason="under_max_lines",
            ),
            event(
                T0 + timedelta(seconds=20),
                follows_trace="t1",
                follow="followed",
                decision="ran_locally",
                reason="under_max_lines",
            ),
            event(
                T0 + timedelta(seconds=5),
                follows_trace="t2",
                follow="fell_back",
                decision="ran_locally",
                reason="file_grep_lines",
                tool="Grep",
            ),
        ],
    )
    got = _read(CodeRepo(ch).mcp_follow_rows(_q()))  # type: ignore[arg-type]
    assert sorted((f.repo, f.followed, f.fell_back) for f in got) == [
        ("acme/api", 0, 1),
        ("acme/web", 1, 0),
    ]


@needs_clickhouse
def test_sessions_are_distinct_across_events_and_calls(ch: _Recorded) -> None:
    # A row of no session ('-'), an event's or a call's, is no session.
    ch.load(
        "code_hook_events",
        [event(T0), event(T0, session_id="s2", namespace="ns-b"), event(T0, session_id="-")],
    )
    ch.load(
        "code_search_trace",
        [
            trace(T0),
            trace(T0, session_id="s3", namespace="ns-b"),
            trace(T0, session_id="-"),
            trace(T0, session_id="s4", consumer="bench"),
        ],
    )
    got = _read(CodeRepo(ch).session_counts(_q()))  # type: ignore[arg-type]
    assert sorted((s.repo, s.sessions) for s in got) == [("", 3), ("acme/api", 1), ("acme/web", 2)]


@needs_clickhouse
def test_counts_of_legacy_rows_own_rows_and_rows_before(ch: _Recorded) -> None:
    ch.load(
        "code_search_outcome",
        [
            outcome(T0, targets=["a", "b"]),
            outcome(T0, action="shunt_pass", targets=["c"]),
            outcome(T0, action="used_in_answer", targets=["d"]),
        ],
    )
    ch.load("code_hook_events", [event(T0, actor="alice")])
    ch.load("code_search_trace", [trace(T0, actor="bob")])
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    assert _read(repo.legacy_shunt_count(_q())) == 3
    assert _read(repo.has_own_rows(_q(), ["alice"])) == 1
    assert _read(repo.has_own_rows(_q(), ["alice", "bob"])) == 2
    assert _read(repo.has_own_rows(_q(), ["carol"])) == 0
    assert _read(repo.has_rows_before(_q())) == 0
    ch.load("code_hook_events", [event(WINDOW.since - timedelta(days=3))])
    assert _read(repo.has_rows_before(_q())) == 1


@needs_clickhouse
def test_scope_activity_counts_events_and_calls_per_namespace(ch: _Recorded) -> None:
    ch.load("code_hook_events", [event(T0), event(T0, namespace="ns-b"), event(T0, org="other")])
    ch.load("code_search_trace", [trace(T0), trace(T0, client=""), trace(T0, namespace="ns-c")])
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    org_wide = _read(repo.scope_activity(ORG, WINDOW, REPORT_CLIENTS))
    assert org_wide == {"ns-a": (1, 1), "ns-b": (1, 0), "ns-c": (0, 1)}
    named = _read(repo.scope_activity(ORG, WINDOW, REPORT_CLIENTS, namespaces=["ns-b"]))
    assert named == {"ns-b": (1, 0)}
    sql = ch.reads[-1][0]
    assert sql.count("namespace IN {ns:Array(String)}") == 2
    assert "namespace IN" not in ch.reads[-2][0]


@needs_clickhouse
def test_every_report_statement_runs_on_4_threads_and_final_keeps_its_indexes(
    ch: _Recorded,
) -> None:
    repo = CodeRepo(ch)  # type: ignore[arg-type]
    q = _q()

    async def every() -> None:
        await repo.scope_activity(ORG, WINDOW, REPORT_CLIENTS)
        for read in (
            repo.funnel_rows,
            repo.answer_outcome_rows,
            repo.top_answer_paths,
            repo.direct_call_rows,
            repo.mcp_follow_rows,
            repo.session_counts,
            repo.legacy_shunt_count,
            repo.has_rows_before,
        ):
            await read(q)
        await repo.has_own_rows(q, ["alice"])

    asyncio.run(every())
    assert len(ch.reads) == 10
    for sql, settings in ch.reads:
        assert settings["max_threads"] == 4
        # A single aggregate row needs no LIMIT; every grouped read has one.
        assert "LIMIT" in sql or "GROUP BY" not in sql
        if "code_hook_events FINAL" in sql:
            assert settings["use_skip_indexes_if_final_exact_mode"] == 0
            assert settings["optimize_move_to_prewhere_if_final"] == 1
            assert settings["do_not_merge_across_partitions_select_final"] == 1


def test_a_window_binds_events_by_millisecond_and_traces_by_second() -> None:
    w = Window(since=datetime(2026, 1, 1, tzinfo=UTC), until=datetime(2026, 1, 29, tzinfo=UTC))
    q = ReportQuery(org=ORG, namespaces=("n",), repos=("r",), clients=("codex",), window=w)
    p = store._params(q)
    assert p["since"] == p["since_s"] == w.since
    assert p["follow_until"] == p["follow_until_s"] == w.until + timedelta(seconds=600)
    assert p["ns"] == ["n"] and p["repos"] == ["r"] and p["clients"] == ["codex"]
