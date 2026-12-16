"""A code trace row and an outcome row record who made the call: the session, client,
actor and origin the request carried (`code_call_identity`), and on an outcome row the
`agent` and `user_id` it named. Query text and arguments are stored as before: the text
as given on a standard namespace, its digest on a restricted one, at every capture
level. CH-free."""

from __future__ import annotations

import asyncio
import contextvars
import json
import time
from collections.abc import Callable, Iterator
from typing import Any

import pytest

import server.code.app.common as cc
import server.identity.app.namespace_classification as nc
from server.auth.context import set_current_auth
from server.auth.jwt import AuthInfo
from server.code.api.models_outcome import CodeOutcomeInput
from server.code.app import outcome
from server.code.app.call_identity import CallIdentity, code_call_identity
from server.identity.app.restricted_access import digest_text
from server.observability import invocation
from server.operations.base import Role
from server.settings import settings
from tests.unit.schema_ddl import column_names

ORG, PUB, PRIV = "acme", "code-pub", "code-priv"
# What a code hook declares on a call (`lib/prompt-context.mjs`), with its client.
HOOK = {"conversation_id": "sess-7", "client": "codex", "origin": "hook", "transport": "http"}
IDENTITY = {"session_id": "sess-7", "client": "codex", "actor": "human:kim", "origin": "hook"}


def _auth(subject: str = "Kim") -> AuthInfo:
    return AuthInfo(
        subject=subject, org=ORG, namespaces=(PUB,), roles=(Role.VIEWER,), is_service_account=False
    )


def _as_caller[T](
    fn: Callable[[], T], declared: dict[str, str] | None = None, auth: AuthInfo | None = None
) -> T:
    """`fn` under a token and the declared invocation values, in a context of its own."""

    def run() -> T:
        set_current_auth(auth)
        with invocation.bind(declared or {}):
            return fn()

    return contextvars.copy_context().run(run)


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[dict[str, Any]]]:
    """Every row a trace or outcome insert sends, by column."""
    captured: list[dict[str, Any]] = []

    class _Inner:
        async def insert(self, table, data, column_names=None, settings=None):
            captured.append({"_table": table, **dict(zip(column_names, data[0], strict=True))})

    class _Client:
        client = _Inner()

    monkeypatch.setattr("server.core.ch.get_client", lambda: _Client())
    monkeypatch.setattr(settings, "code_trace_log_enabled", True)
    nc.reset()
    nc._cache[ORG] = (1e12, frozenset({PRIV}))
    yield captured
    nc.reset()


def _schedule(ns: str = PUB, **kw: Any) -> None:
    base: dict[str, Any] = dict(
        org=ORG,
        ns=ns,
        op="code.search",
        query="keeper session timeout",
        route="hybrid",
        returned_ids=["u1"],
        returned_paths=["src/Keeper.cpp"],
        returned_scores=[0.9],
        top_k=10,
        tokens_returned=40,
        abstain=False,
        retrieval_risk="low",
        embedding_model="m",
        started_monotonic=time.monotonic(),
        trace_run_id="run-1",
        args={"path_prefix": "src/", "top_k": 10},
        as_of={},
    )
    cc.schedule_code_trace(**{**base, **kw})


def _flushed(rows: list[dict[str, Any]], schedule: Callable[[], None]) -> list[dict[str, Any]]:
    async def go() -> None:
        schedule()
        await asyncio.gather(*list(cc._TRACE_TASKS))

    asyncio.run(go())
    return rows


def _identity(row: dict[str, Any]) -> dict[str, str]:
    return {c: row[c] for c in ("session_id", "client", "actor", "origin")}


# ---- the trace row


def test_a_trace_row_carries_the_identity_the_request_declared(rows) -> None:
    (row,) = _flushed(rows, lambda: _as_caller(_schedule, HOOK, _auth()))
    assert _identity(row) == IDENTITY
    assert list(row)[1:] == cc.TRACE_COLUMNS


def test_a_call_that_declares_nothing_is_unattributed(rows) -> None:
    (row,) = _flushed(rows, lambda: _as_caller(_schedule))
    assert _identity(row) == {"session_id": "-", "client": "sdk", "actor": "-", "origin": "unknown"}


def test_the_identity_is_read_on_the_request_path_before_the_deferred_write(
    rows, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The identity is read once, while the request schedules the write, and the deferred
    write stores what that read returned."""
    reads: list[CallIdentity] = []

    def read() -> CallIdentity:
        reads.append(ident := code_call_identity())
        return ident

    monkeypatch.setattr(cc, "code_call_identity", read)

    async def go() -> None:
        _as_caller(_schedule, HOOK, _auth())
        assert len(reads) == 1 and rows == [], "read while scheduling, before the insert"
        await asyncio.gather(*list(cc._TRACE_TASKS))

    asyncio.run(go())
    (row,) = rows
    assert len(reads) == 1 and _identity(row) == IDENTITY


def test_the_identity_columns_are_the_last_of_the_table_s_columns() -> None:
    table = column_names("code_search_trace")
    assert set(cc.TRACE_COLUMNS) <= set(table)
    assert cc.TRACE_COLUMNS[-4:] == ["session_id", "client", "actor", "origin"]
    assert table[-4:] == cc.TRACE_COLUMNS[-4:], "the migration appends them, N-1 omits them"


def test_a_validation_failure_row_carries_the_identity(rows) -> None:
    body = {"org": ORG, "namespace": PUB, "query": "needle", "top_k": -1}
    errors = [{"loc": ["top_k"], "msg": "must be positive", "type": "value_error"}]

    def refuse() -> None:
        filed = {"org": ORG, "namespace": PUB, "agent": "-", "user_id": "-", "session_id": "-"}
        cc.schedule_code_trace_validation_failure("code.search", body, errors, filed)

    (row,) = _flushed(rows, lambda: _as_caller(refuse, HOOK, _auth()))
    assert row["route"] == "validation_failed" and row["error_code"] == "VALIDATION_FAILED"
    assert _identity(row) == IDENTITY


# ---- query and arguments stored as before


@pytest.mark.parametrize("level", ["off", "query", "all"])
def test_a_standard_namespace_stores_the_query_as_given_at_every_capture_level(
    rows, monkeypatch: pytest.MonkeyPatch, level: str
) -> None:
    monkeypatch.setattr(settings, "langfuse_capture_io_level", level)
    (row,) = _flushed(rows, lambda: _as_caller(_schedule, HOOK, _auth()))
    assert row["query"] == "keeper session timeout"
    assert json.loads(row["args_json"]) == {"path_prefix": "src/", "top_k": 10}
    assert row["returned_paths"] == ["src/Keeper.cpp"] and row["redacted"] == 0


@pytest.mark.parametrize("level", ["off", "all"])
def test_a_restricted_namespace_stores_the_query_s_digest(
    rows, monkeypatch: pytest.MonkeyPatch, level: str
) -> None:
    monkeypatch.setattr(settings, "langfuse_capture_io_level", level)
    (row,) = _flushed(rows, lambda: _as_caller(lambda: _schedule(PRIV), HOOK, _auth()))
    assert row["query"] == digest_text("keeper session timeout")
    assert json.loads(row["args_json"]) == {"path_prefix_n": 1, "top_k": 10}
    assert row["returned_paths"] == [] and row["redacted"] == 1
    assert _identity(row) == IDENTITY, "a restricted row still says who asked"


# ---- the outcome row


def _outcome(rows: list[dict[str, Any]], inp: CodeOutcomeInput) -> dict[str, Any]:
    async def go() -> None:
        set_current_auth(_auth())
        with invocation.bind(HOOK):
            out = await outcome.handle_code_outcome(inp)
        assert out.recorded is True

    contextvars.copy_context().run(lambda: asyncio.run(go()))
    (row,) = rows
    assert row.pop("_table") == "loom.code_search_outcome"
    return row


def test_an_outcome_row_carries_the_identity_tuple_and_the_caller(rows, monkeypatch) -> None:
    monkeypatch.setattr(outcome, "record_code_shunt", lambda **kw: None)
    inp = CodeOutcomeInput(
        org=ORG,
        namespace=PUB,
        agent="reviewer",
        user_id="u-42",
        action="shunt_pass",
        targets=["Read"],
        source="modified",
        tokens_saved=12,
        spans=["src/a.cpp:1-9"],
    )
    assert _outcome(rows, inp) == {
        "org": ORG,
        "namespace": PUB,
        "trace_run_id": "",
        "action": "shunt_pass",
        "targets": ["Read"],
        "source": "modified",
        "tokens_saved": 12,
        "spans": ["src/a.cpp:1-9"],
        "agent": "reviewer",
        "user_id": "u-42",
        "session_id": "sess-7",
        "client": "codex",
        "actor": "human:kim",
    }


def test_an_outcome_row_that_names_no_agent_or_user_takes_the_defaults(rows, monkeypatch) -> None:
    monkeypatch.setattr(outcome, "record_code_shunt", lambda **kw: None)
    inp = CodeOutcomeInput(org=ORG, namespace=PUB, agent="", user_id="", action="shunt_hit")
    row = _outcome(rows, inp)
    assert (row["agent"], row["user_id"]) == ("-", "-")
    assert set(row) <= set(column_names("code_search_outcome"))
