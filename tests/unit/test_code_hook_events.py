"""`code.hook_events`: each posted event is kept or dropped on its own (one reason per
check), a kept event is stamped with the request's identity and stored as a
`loom.code_hook_events` row, with its pattern digested when it reads as a secret and its
path and pattern digested on a restricted namespace, and the batch is one waited insert
whose dedup token names its events. CH-free."""

from __future__ import annotations

import asyncio
import contextvars
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

import server.code.app.common as cc
import server.identity.app.namespace_classification as nc
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.code.api.models_hook_events import CodeHookEventsInput
from server.code.app import hook_events as app
from server.code.domain import hook_events as domain
from server.code.domain.clients import HOOK_CLIENTS
from server.code.store.index.agent_use import HOOK_EVENT_COLUMNS, hook_event_row
from server.core.ch_writes import async_insert_settings
from server.identity.app.restricted_access import digest_text
from server.observability import invocation
from server.operations.base import Role
from server.settings import settings
from tests.unit.schema_ddl import column_names

ORG, PUB, PRIV = "acme", "code-pub", "code-priv"
NOW = datetime(2026, 3, 2, 12, 0, tzinfo=UTC)
NOW_MS = int(NOW.timestamp() * 1000)
SECRET = "password=hunter2xyz"
# What a hook declares on its post (`lib/prompt-context.mjs`).
HOOK = {"conversation_id": "sess-header", "client": "codex", "origin": "hook", "transport": "http"}


def _event(n: int = 1, **kw: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "event_id": f"{n:020x}",
        "ts_ms": NOW_MS - 1000,
        "tool": "Read",
        "path": "src/server.py",
        "decision": "ran_locally",
        "reason": "under_max_lines",
        "tokens": 120,
    }
    return {**base, **kw}


def _batch(*events: Any) -> domain.Batch:
    return domain.validate_batch(list(events), now=NOW)


# ---- one event's checks


@pytest.mark.parametrize(
    ("event", "reason"),
    [
        ({}, "invalid"),
        ({**_event(), "ts_ms": "soon"}, "invalid"),
        (_event(event_id="XYZ"), "invalid"),
        (_event(tool="Bash:CAT"), "invalid"),
        (_event(tool="rm -rf /"), "invalid"),
        (_event(decision="refused"), "invalid"),
        (_event(as_of_commit="abc"), "invalid"),
        (_event(path="x" * 1025), "invalid"),
        (_event(pattern="p" * 257), "invalid"),
        (_event(tokens=-1), "invalid"),
        (_event(reason="made_up"), "unknown_reason"),
        (_event(decision="answered", reason="under_max_lines"), "unknown_reason"),
        (_event(decision="observed", reason=""), "unknown_reason"),
        (_event(path="/etc/passwd"), "invalid"),
        (_event(path="src/../../etc/passwd"), "invalid"),
        (_event(path="..\\secrets"), "invalid"),
        (_event(path="~/notes.txt"), "invalid"),
        (_event(path="C:/repo/a.py"), "invalid"),
        (_event(path="\\\\host\\share"), "invalid"),
        (_event(path="src/a\x01.py"), "invalid"),
        (_event(start_line=10, end_line=5), "invalid"),
        (_event(follow="followed"), "invalid"),
        (_event(follows_event=f"{9:020x}"), "invalid"),
        (_event(follows_trace="run-1"), "invalid"),
        (_event(follow="followed", follows_event=f"{9:020x}", follows_trace="run-1"), "invalid"),
        (_event(ts_ms=NOW_MS - 31 * 86_400_000), "stale_ts"),
        (_event(ts_ms=NOW_MS + 11 * 60_000), "future_ts"),
    ],
)
def test_an_event_that_fails_a_check_is_dropped_under_its_reason(event: Any, reason: str) -> None:
    batch = _batch(event)
    assert batch.accepted == []
    assert batch.dropped == {reason: 1}


@pytest.mark.parametrize(
    "event",
    [
        _event(),
        _event(decision="answered", reason="", answer_tokens=40, answer_op="code.outline"),
        _event(decision="no_full_answer", reason="index_timeout"),
        _event(decision="observed", reason="tool_follow", tool="code_symbol"),
        _event(tool="Bash:git-grep", pattern="def handle", path=""),
        _event(tool="Shell:rg"),
        _event(follow="re_ran", follows_event=f"{9:020x}", reason="repeat_allowed"),
        _event(follow="fell_back", follows_trace="run-1", tool="Grep"),
        _event(start_line=10, end_line=0),
        _event(start_line=10, end_line=10),
        _event(path=".github/workflows/ci.yml"),
        _event(ts_ms=NOW_MS - 29 * 86_400_000),
        _event(ts_ms=NOW_MS + 9 * 60_000),
    ],
)
def test_a_well_formed_event_is_kept(event: dict[str, Any]) -> None:
    batch = _batch(event)
    assert [e.event_id for e in batch.accepted] == [event["event_id"]]
    assert batch.dropped == {}


def test_a_kept_path_loses_its_leading_dot_slashes() -> None:
    (kept,) = _batch(_event(path="././src/a.py")).accepted
    assert kept.path == "src/a.py"


def test_a_repeated_event_id_is_dropped_and_every_event_is_counted_once() -> None:
    events = [_event(1), _event(1, tool="Grep"), _event(2, path="/abs"), _event(3), {}]
    batch = _batch(*events)
    assert [e.event_id for e in batch.accepted] == [f"{1:020x}", f"{3:020x}"]
    assert batch.dropped == {"invalid": 3}
    assert len(batch.accepted) + batch.dropped.total() == len(events)


def test_the_dropped_reasons_are_the_closed_set() -> None:
    assert domain.DROPPED_REASONS == (
        "invalid",
        "stale_ts",
        "future_ts",
        "unknown_reason",
        "log_off",
    )


# ---- the handler


def _auth(subject: str = "Kim") -> AuthInfo:
    return AuthInfo(
        subject=subject,
        org=ORG,
        namespaces=(PUB, PRIV),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )


class _CH:
    """Records each insert with its settings; `fail` raises from it."""

    def __init__(self, fail: Exception | None = None) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []
        self.fail = fail

    async def insert(self, table, rows, settings=None, **_):
        if self.fail is not None:
            raise self.fail
        self.inserts.append((table, rows, dict(settings or {})))


@pytest.fixture
def ch(monkeypatch: pytest.MonkeyPatch) -> Iterator[_CH]:
    fake = _CH()
    monkeypatch.setattr("server.core.ch.get_client", lambda: fake)
    monkeypatch.setattr(settings, "code_intel_enabled", True)
    monkeypatch.setattr(settings, "code_trace_log_enabled", True)
    monkeypatch.setattr(app, "utc_now", lambda: NOW)
    nc.reset()
    nc._cache[ORG] = (1e12, frozenset({PRIV}))
    yield fake
    nc.reset()


def _post(
    body: dict[str, Any],
    declared: dict[str, str] | None = None,
    auth: AuthInfo | None = None,
) -> Any:
    inp = CodeHookEventsInput.model_validate(
        {"org": ORG, "namespace": PUB, "session_id": "sess-body", **body}
    )

    async def go() -> Any:
        set_current_auth(auth or _auth())
        with invocation.bind(HOOK if declared is None else declared):
            return await app.handle_code_hook_events(inp)

    return contextvars.copy_context().run(lambda: asyncio.run(go()))


def _rows(ch: _CH) -> list[dict[str, Any]]:
    return [row for _, rows, _ in ch.inserts for row in rows]


def test_a_kept_event_is_stored_whole_with_the_request_s_identity(ch: _CH) -> None:
    event = _event(
        7,
        tool="Grep",
        path="./src/keeper.py",
        start_line=3,
        end_line=40,
        pattern="def keep",
        decision="answered",
        reason="",
        tokens=900,
        answer_tokens=150,
        answer_op="code.outline",
        answer_tool="code.read",
        as_of_commit="a" * 40,
        base_commit="b" * 40,
        trace_run_id="run-9",
    )
    out = _post({"agent": "coder", "user_id": "u-1", "hook_version": "1.2.300", "events": [event]})
    assert out.model_dump() == {"recorded": 1, "dropped": 0, "dropped_reasons": {}}
    ((table, rows, _),) = ch.inserts
    assert table == "loom.code_hook_events"
    assert rows == [
        {
            "ts": NOW - timedelta(seconds=1),
            "org": ORG,
            "namespace": PUB,
            "agent": "coder",
            "user_id": "u-1",
            "session_id": "sess-body",
            "client": "codex",
            "actor": "human:kim",
            "event_id": f"{7:020x}",
            "tool": "Grep",
            "path": "src/keeper.py",
            "start_line": 3,
            "end_line": 40,
            "pattern": "def keep",
            "decision": "answered",
            "reason": "",
            "tokens": 900,
            "answer_tokens": 150,
            "answer_op": "code.outline",
            "answer_tool": "code.read",
            "as_of_commit": "a" * 40,
            "base_commit": "b" * 40,
            "follows_event": "",
            "follows_trace": "",
            "follow": "none",
            "trace_run_id": "run-9",
            "redacted": 0,
            "hook_version": "1.2.300",
        }
    ]


def test_the_row_carries_the_table_s_columns_but_ingested_at() -> None:
    """`HOOK_EVENT_COLUMNS` is loom.code_hook_events's column list without the DDL's
    `ingested_at`, in order, and the row builder fills exactly those."""
    table = column_names("code_hook_events", materialized=False)
    assert list(HOOK_EVENT_COLUMNS) == [c for c in table if c != "ingested_at"]
    (event,) = _batch(_event()).accepted
    row = hook_event_row(
        event,
        org=ORG,
        ns=PUB,
        agent="-",
        user_id="-",
        session_id="s",
        client="unknown",
        actor="-",
        hook_version="",
        path=event.path,
        pattern="",
        redacted=False,
    )
    assert tuple(row) == HOOK_EVENT_COLUMNS


def test_the_ts_is_the_event_s_millisecond_exactly() -> None:
    (event,) = _batch(_event(ts_ms=NOW_MS - 1)).accepted
    row = hook_event_row(
        event,
        org=ORG,
        ns=PUB,
        agent="-",
        user_id="-",
        session_id="s",
        client="unknown",
        actor="-",
        hook_version="",
        path="",
        pattern="",
        redacted=False,
    )
    assert row["ts"] == NOW - timedelta(milliseconds=1)


def test_a_line_number_past_uint32_is_held_at_its_top() -> None:
    (event,) = _batch(_event(start_line=2**33, end_line=2**34)).accepted
    row = hook_event_row(
        event,
        org=ORG,
        ns=PUB,
        agent="-",
        user_id="-",
        session_id="s",
        client="unknown",
        actor="-",
        hook_version="",
        path="",
        pattern="",
        redacted=False,
    )
    assert row["start_line"] == row["end_line"] == 0xFFFFFFFF


def test_the_batch_is_one_waited_insert_named_by_its_token(ch: _CH) -> None:
    events = [_event(1), _event(2)]
    _post({"events": events})
    ((_, _, sent),) = ch.inserts
    accepted = _batch(*events).accepted
    assert sent == {
        **async_insert_settings(),
        "insert_deduplication_token": app.batch_token(ORG, PUB, "sess-body", accepted),
    }
    assert sent["wait_for_async_insert"] == 1


def test_the_batch_token_ignores_event_order_and_follows_membership() -> None:
    a, b, c = (_batch(_event(n)).accepted[0] for n in (1, 2, 3))
    token = app.batch_token(ORG, PUB, "s", [a, b])
    assert token == app.batch_token(ORG, PUB, "s", [b, a])
    assert token.startswith("hook:") and len(token) == 45
    assert token != app.batch_token(ORG, PUB, "s", [a, b, c])
    assert token != app.batch_token(ORG, PUB, "s", [a])
    assert token != app.batch_token(ORG, PUB, "other", [a, b])
    assert token != app.batch_token(ORG, "code-other", "s", [a, b])


def test_dropped_events_are_counted_and_never_stored(ch: _CH) -> None:
    events = [_event(1), _event(2, path="/abs"), _event(3, reason="nope"), {"tool": "Read"}]
    out = _post({"events": events})
    assert (out.recorded, out.dropped) == (1, 3)
    assert out.dropped_reasons == {"invalid": 2, "unknown_reason": 1}
    assert [r["event_id"] for r in _rows(ch)] == [f"{1:020x}"]


def test_a_batch_with_nothing_kept_sends_no_insert(ch: _CH) -> None:
    out = _post({"events": [_event(path="/abs")]})
    assert (out.recorded, out.dropped) == (0, 1)
    assert ch.inserts == []


def test_with_the_trace_log_off_every_event_is_dropped_as_log_off(ch: _CH, monkeypatch) -> None:
    monkeypatch.setattr(settings, "code_trace_log_enabled", False)
    out = _post({"events": [_event(1), _event(2, path="/abs")]})
    assert out.model_dump() == {"recorded": 0, "dropped": 2, "dropped_reasons": {"log_off": 2}}
    assert ch.inserts == []
    assert _post({"events": []}).model_dump() == {
        "recorded": 0,
        "dropped": 0,
        "dropped_reasons": {},
    }


def test_an_insert_failure_reaches_the_caller(monkeypatch, ch: _CH) -> None:
    """A hook posts a batch again after a non-2xx, so the failure is not swallowed."""
    ch.fail = RuntimeError("ClickHouse is down")
    with pytest.raises(RuntimeError, match="ClickHouse is down"):
        _post({"events": [_event()]})


# ---- what the row stores of the path and the pattern


@pytest.mark.parametrize("level", ["off", "query", "all"])
def test_a_pattern_is_stored_as_posted_at_every_capture_level(ch: _CH, monkeypatch, level) -> None:
    monkeypatch.setattr(settings, "langfuse_capture_io_level", level)
    _post({"events": [_event(tool="Grep", pattern="def handle_request")]})
    ((row),) = _rows(ch)
    assert (row["pattern"], row["path"], row["redacted"]) == (
        "def handle_request",
        "src/server.py",
        0,
    )


def test_a_pattern_that_reads_as_a_secret_is_stored_as_its_digest(ch: _CH) -> None:
    _post({"events": [_event(tool="Grep", pattern=SECRET)]})
    ((row),) = _rows(ch)
    assert row["pattern"] == digest_text(SECRET)
    assert (row["path"], row["redacted"]) == ("src/server.py", 0)


@pytest.mark.parametrize("pattern", ["def handle_request", SECRET])
def test_a_restricted_namespace_stores_digests_of_the_path_and_the_pattern(
    ch: _CH, pattern: str
) -> None:
    _post({"namespace": PRIV, "events": [_event(1, tool="Grep", pattern=pattern)]})
    ((row),) = _rows(ch)
    assert row["path"] == digest_text("src/server.py")
    assert row["pattern"] == digest_text(pattern)
    assert row["redacted"] == 1


def test_a_restricted_row_keeps_an_empty_path_and_pattern_empty(ch: _CH) -> None:
    _post({"namespace": PRIV, "events": [_event(path="")]})
    ((row),) = _rows(ch)
    assert (row["path"], row["pattern"], row["redacted"]) == ("", "", 1)


# ---- identity


@pytest.mark.parametrize(
    ("body_client", "declared", "stored"),
    [
        # a hook client in the body wins over the header, in any letter case
        ("cursor", HOOK, "cursor"),
        ("Cursor", {}, "cursor"),
        # the default, or a client that is no hook client, lets the header fill in
        ("unknown", HOOK, "codex"),
        ("dashboard", HOOK, "codex"),
        ("sdk", HOOK, "codex"),
        # a header that names no hook client, or none, stores unknown
        ("unknown", {**HOOK, "client": "mcp"}, "unknown"),
        ("unknown", {"origin": "hook"}, "unknown"),
        ("unknown", {}, "unknown"),
        ("dashboard", {"transport": "mcp"}, "unknown"),
    ],
)
def test_the_stored_client_is_a_hook_client_or_unknown(
    ch: _CH, body_client: str, declared: dict[str, str], stored: str
) -> None:
    _post({"client": body_client, "events": [_event()]}, declared)
    ((row),) = _rows(ch)
    assert row["client"] == stored
    assert row["client"] in {*HOOK_CLIENTS, "unknown"}


def test_the_session_is_the_body_s_and_the_actor_the_token_s(ch: _CH) -> None:
    _post({"actor": "human:mallory", "events": [_event()]}, auth=_auth("Ada"))
    ((row),) = _rows(ch)
    assert row["session_id"] == "sess-body"
    assert row["actor"] == "human:ada"


def test_with_no_token_the_actor_is_a_dash(ch: _CH) -> None:
    async def go() -> None:
        set_current_auth(None)
        with invocation.bind(HOOK):
            await app.handle_code_hook_events(
                CodeHookEventsInput(org=ORG, namespace=PUB, session_id="s", events=[_event()])
            )

    contextvars.copy_context().run(lambda: asyncio.run(go()))
    ((row),) = _rows(ch)
    assert row["actor"] == "-"


@pytest.mark.parametrize(
    "body",
    [
        {"session_id": "has space"},
        {"session_id": ""},
        {"events": [{}] * 201},
        {"events": "not a list"},
        # an event is an object; what it holds is checked one event at a time
        {"events": ["not an object"]},
    ],
)
def test_the_envelope_is_refused_at_validation(body: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        CodeHookEventsInput.model_validate({"session_id": "s", "events": [], **body})


def test_a_session_is_required() -> None:
    with pytest.raises(ValueError):
        CodeHookEventsInput.model_validate({"events": []})


def test_mcp_neither_lists_nor_calls_it_and_says_why() -> None:
    """The code hook posts over HTTP; an agent on MCP is told there is nothing to call,
    whatever the deployment serves of the code upload ops."""
    from server.operations import toolsets
    from server.operations.registry import OPERATIONS_BY_NAME
    from server.transport import mcp_op

    assert "code.hook_events" in toolsets._MCP_HIDDEN_OPS
    op = OPERATIONS_BY_NAME["code.hook_events"]
    assert not toolsets.listed_under_all(op, code_upload_tools=True)
    assert mcp_op.hidden_refusal(op.name, None) == {
        "error": "code.hook_events exists but is not callable on this MCP connection",
        "code": "OP_NOT_ON_MCP",
        "instead": "the code hook posts what it checked; nothing to call",
    }


# ---- the counter


class _Counter:
    def __init__(self) -> None:
        self.adds: list[tuple[int, dict[str, str]]] = []

    def add(self, n: int, attributes: dict[str, str]) -> None:
        self.adds.append((n, attributes))


@pytest.fixture
def counter(monkeypatch: pytest.MonkeyPatch) -> _Counter:
    fake = _Counter()
    monkeypatch.setattr(cc, "_HOOK_EVENTS_COUNTER", fake)
    return fake


def test_the_counter_counts_each_decision_and_each_dropped_reason(ch: _CH, counter) -> None:
    events = [_event(1), _event(2), _event(3, decision="answered", reason=""), {}]
    _post({"client": "cursor", "events": events})
    assert sorted(counter.adds, key=lambda a: (a[1]["decision"], a[1]["reason"])) == [
        (1, {"client": "cursor", "decision": "answered", "reason": ""}),
        (1, {"client": "cursor", "decision": "dropped", "reason": "invalid"}),
        (2, {"client": "cursor", "decision": "ran_locally", "reason": ""}),
    ]


def test_every_counter_attribute_comes_from_a_closed_set(ch: _CH, counter, monkeypatch) -> None:
    posts: list[Callable[[], Any]] = [
        lambda: _post({"client": "made-up", "events": [_event(1), _event(2, ts_ms=0)]}),
        lambda: _post({"events": [_event(3, decision="observed", reason="refusal_unverified")]}),
    ]
    for post in posts:
        post()
    monkeypatch.setattr(settings, "code_trace_log_enabled", False)
    _post({"events": [_event(4)]})
    for _, attrs in counter.adds:
        assert set(attrs) == {"client", "decision", "reason"}
        assert attrs["client"] in {*HOOK_CLIENTS, "unknown"}
        assert attrs["decision"] in {*domain.DECISIONS, "dropped"}
        assert attrs["reason"] in {*domain.DROPPED_REASONS, ""}
    assert {a["reason"] for _, a in counter.adds} == {"", "stale_ts", "log_off"}


def test_the_counter_never_fails_the_op(ch: _CH, monkeypatch) -> None:
    class _Broken:
        def add(self, *_: Any, **__: Any) -> None:
            raise RuntimeError("meter gone")

    monkeypatch.setattr(cc, "_HOOK_EVENTS_COUNTER", _Broken())
    assert _post({"events": [_event()]}).recorded == 1
