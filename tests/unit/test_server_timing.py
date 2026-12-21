"""Every /v1 answer says what it spent.

Diagnosis of a slow page started from trace queries every time; the
standard `Server-Timing` header puts the request's time, the handler's part of it,
ClickHouse time and bytes read, and pooled Postgres statements, into the network panel
the person reporting it already has open.

The two store parts, `ch` and `pg`, go to a request that reads the whole namespace. A
request that reads below it (a token pinned to a user, an `own_user` or `own_session`
scope, a scope that does not resolve) is answered with `app`, `handler` and `provider`
alone, and its ledger row keeps every figure."""

from __future__ import annotations

import re
from collections.abc import Callable
from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import BaseModel

import server.auth.bearer as bearer_mod
from server.auth.jwt import AuthInfo, TokenError
from server.core import request_work
from server.identity.domain import read_scope
from server.operations.base import Role
from server.settings import settings
from server.transport.http import server_timing_header
from tests.unit.nesting_transports import IDENT, probe, wire
from tests.unit.principals import principal


def test_app_time_alone_when_no_work_bag_is_bound() -> None:
    request_work._current.set(None)
    assert server_timing_header(123, narrowed=False) == "app;dur=123"


def test_the_handlers_part_follows_the_request_time() -> None:
    request_work._current.set(None)
    assert server_timing_header(123, 40, narrowed=False) == "app;dur=123, handler;dur=40"


def test_clickhouse_time_and_bytes_ride_when_statements_ran() -> None:
    bag = request_work.begin()
    bag.ch_statements, bag.ch_elapsed_ms, bag.ch_read_bytes = 3, 45.67, 12_300_000
    h = server_timing_header(200, narrowed=False)
    assert h.startswith('app;dur=200, ch;dur=45.7;desc="3 statements, 12.3 MB"')
    bag.ch_statements, bag.ch_read_bytes = 1, 512_000
    assert 'desc="1 statement, 512 kB"' in server_timing_header(7, narrowed=False)
    request_work._current.set(None)


def test_postgres_statements_ride_with_their_time() -> None:
    request_work.begin()
    request_work.note_pg_wait(4.0)  # the wait is on the ledger row, not in `pg`
    request_work.note_pg_statement(2.04)
    request_work.note_pg_statement(1.0)
    assert server_timing_header(5, narrowed=False) == 'app;dur=5, pg;dur=3.0;desc="2 statements"'
    request_work.begin()
    request_work.note_pg_statement(0.5)
    assert 'pg;dur=0.5;desc="1 statement"' in server_timing_header(5, narrowed=False)
    request_work._current.set(None)


def test_a_bag_with_no_statements_adds_nothing() -> None:
    request_work.begin()
    assert server_timing_header(9, narrowed=False) == "app;dur=9"
    request_work._current.set(None)


def test_the_endpoint_sets_server_timing() -> None:
    """The stamp of a successful answer sets `Server-Timing`, the one timing header."""
    from starlette.responses import Response

    from server.transport import http as http_mod

    request_work._current.set(None)
    r = Response()
    http_mod._stamp_timing(r, 42, narrowed=False)
    assert r.headers["Server-Timing"] == "app;dur=42" and "X-Server-Timing-Ms" not in r.headers


def test_a_stamp_that_names_no_scope_is_refused() -> None:
    """`narrowed` has no default on the header or its stamp: a call that leaves it out
    raises. A default put back on either fails here."""
    from starlette.responses import Response

    from server.transport import http as http_mod

    with pytest.raises(TypeError):
        server_timing_header(1)
    with pytest.raises(TypeError):
        http_mod._stamp_timing(Response(), 1)


def test_the_header_of_a_narrowed_request_keeps_the_provider_wait() -> None:
    """`narrowed` leaves out the two store parts and nothing else: the provider wait
    stays. A header that drops `provider` with them fails here."""
    bag = request_work.begin()
    bag.provider_wait_ms = 310.0
    bag.ch_statements, bag.ch_elapsed_ms, bag.ch_read_bytes = 1, 37.5, 48_200_000
    request_work.note_pg_statement(2.5)
    assert server_timing_header(400, 350, narrowed=True) == (
        "app;dur=400, handler;dur=350, provider;dur=310.0"
    )
    assert server_timing_header(400, 350, narrowed=False) == (
        "app;dur=400, handler;dur=350, provider;dur=310.0, "
        'ch;dur=37.5;desc="1 statement, 48.2 MB", pg;dur=2.5;desc="1 statement"'
    )
    request_work._current.set(None)


# --- through the router --------------------------------------------------------------


def _token(**claims: str) -> AuthInfo:
    return principal(Role.VIEWER, org="o", namespaces=("n",), subject="alice", **claims)


# Bearer -> the token it verifies as.
_TOKENS = {
    "whole-namespace": _token(),
    "pinned": _token(read_user_id="u1"),
    "own-user": _token(read_scope="own_user"),
    "own-session": _token(read_scope="own_session"),
}
# What one ClickHouse statement of the probe's handler reports, and its Postgres statement.
_SUMMARY = {"read_rows": "1000000", "read_bytes": "48200000", "elapsed_ns": "37500000"}
_PG_MS = 2.5
_STORE_FIGURES = {
    "out_ch_statements": "1",
    "out_ch_read_rows": "1000000",
    "out_ch_read_bytes": "48200000",
    "out_ch_elapsed_ms": "37.5",
    "out_pg_statements": "1",
    "out_pg_elapsed_ms": "2.5",
    "out_pg_wait_ms": "0.0",
}


class _Plain(BaseModel):
    org: str
    namespace: str
    agent: str = "-"


class _Scoped(_Plain):
    user_id: str | None = None
    session_id: str | None = None
    read_scope: str | None = None


class _Out(BaseModel):
    ok: bool = True


async def _two_stores(_inp: Any) -> _Out:
    """A handler that ran one ClickHouse statement and one Postgres statement."""
    request_work.note_ch_summary(dict(_SUMMARY))
    request_work.note_pg_statement(_PG_MS)
    return _Out()


def _metrics(header: str) -> list[str]:
    """The metric names of a `Server-Timing` header, in its order."""
    return re.findall(r"(?:^|, )([a-z]+);dur=", header)


@pytest.fixture
def served(monkeypatch: pytest.MonkeyPatch) -> tuple[Callable[..., Any], list[Any]]:
    """Two probe reads behind the real router and the real read scope gate, one whose
    input names a user, a session and a read scope and one whose input names none, with
    each bearer verified as its made-up token: `send(bearer, **arguments)` answers the
    HTTP response, with no `Authorization` header when `bearer` is None, and the list
    holds the ledger rows as the transport builds them."""
    rows: list[Any] = []
    ops = {
        True: probe("test.timing_scoped", _Scoped, _Out, _two_stores, writes=False),
        False: probe("test.timing_plain", _Plain, _Out, _two_stores, writes=False),
    }
    wired = wire(monkeypatch, list(ops.values()), rows)

    def _verify(bearer: str) -> AuthInfo:
        if bearer not in _TOKENS:
            raise TokenError("bad token")
        return _TOKENS[bearer]

    monkeypatch.setattr(bearer_mod, "authenticate_token", AsyncMock(side_effect=_verify))
    for op in ops.values():
        monkeypatch.setitem(read_scope.NARROW_SAFE_OPS, op.name, "a probe: it reads no memory")

    def send(bearer: str | None, *, scoped: bool = True, **arguments: str) -> Any:
        return wired.http.post(
            f"/v1/{ops[scoped].name}",
            json={**IDENT, **arguments},
            headers={"Authorization": f"Bearer {bearer}"} if bearer is not None else {},
        )

    return send, rows


@pytest.mark.parametrize(
    ("bearer", "scoped", "arguments"),
    [
        pytest.param("pinned", True, {}, id="token-pinned-to-a-user"),
        pytest.param("own-user", True, {"user_id": "u1"}, id="own-user-token"),
        pytest.param(
            "own-session", True, {"user_id": "u1", "session_id": "s1"}, id="own-session-token"
        ),
        pytest.param(
            "whole-namespace",
            True,
            {"read_scope": "own_user", "user_id": "u1"},
            id="body-asks-own-user",
        ),
        pytest.param(
            "whole-namespace",
            True,
            {"read_scope": "own_session", "user_id": "u1", "session_id": "s1"},
            id="body-asks-own-session",
        ),
        pytest.param("own-user", False, {}, id="scope-that-does-not-resolve"),
    ],
)
def test_a_narrowed_requests_header_has_no_store_figures(
    served: tuple[Callable[..., Any], list[Any]],
    bearer: str,
    scoped: bool,
    arguments: dict[str, str],
) -> None:
    """A request that reads below the whole namespace is answered with `app` and
    `handler` alone, whether its token or its body narrows it, and when its scope does
    not resolve. A stamp that does not read the request's scope fails this."""
    send, _rows = served
    answer = send(bearer, scoped=scoped, **arguments)
    assert answer.status_code == 200, answer.text
    assert _metrics(answer.headers["Server-Timing"]) == ["app", "handler"]
    assert "desc=" not in answer.headers["Server-Timing"]


def test_a_whole_namespace_requests_header_keeps_its_store_figures(
    served: tuple[Callable[..., Any], list[Any]],
) -> None:
    """A request that reads the whole namespace is told what its statements read, whether
    its body names no scope or names `namespace`."""
    send, _rows = served
    for arguments in ({}, {"read_scope": "namespace"}, {"user_id": "u1"}):
        answer = send("whole-namespace", **arguments)
        assert answer.status_code == 200, answer.text
        timing = answer.headers["Server-Timing"]
        assert _metrics(timing) == ["app", "handler", "ch", "pg"]
        assert timing.endswith(
            'ch;dur=37.5;desc="1 statement, 48.2 MB", pg;dur=2.5;desc="1 statement"'
        )


def test_a_request_with_no_token_is_stamped_by_the_scope_its_body_asks(
    served: tuple[Callable[..., Any], list[Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """On a server that verifies no token, a request sent with none reads the scope its
    body asks: one that narrows to a user is answered with `app` and `handler` alone, and
    the same request without the narrowing keeps `ch` and `pg`. A stamp that does not find
    the scope bound for a request with no token fails the first."""
    send, _rows = served
    monkeypatch.setattr(settings, "auth_required", False)
    monkeypatch.setattr(type(settings), "auth_actually_required", lambda _s: False)
    narrowed = send(None, read_scope="own_user", user_id="u1")
    assert narrowed.status_code == 200, narrowed.text
    assert _metrics(narrowed.headers["Server-Timing"]) == ["app", "handler"]
    assert "desc=" not in narrowed.headers["Server-Timing"]
    whole = send(None, user_id="u1")
    assert whole.status_code == 200, whole.text
    assert _metrics(whole.headers["Server-Timing"]) == ["app", "handler", "ch", "pg"]
    assert whole.headers["Server-Timing"].endswith(
        'ch;dur=37.5;desc="1 statement, 48.2 MB", pg;dur=2.5;desc="1 statement"'
    )


@pytest.mark.parametrize("bearer", ["pinned", "whole-namespace"])
def test_the_ledger_row_of_a_narrowed_request_keeps_its_store_figures(
    served: tuple[Callable[..., Any], list[Any]], bearer: str
) -> None:
    """The row of a request holds every store figure of its statements, narrowed or not:
    what the header leaves out is still on the row an operator reads."""
    send, rows = served
    assert send(bearer).status_code == 200
    (row,) = [r for r in rows if r.operation == "test.timing_scoped"]
    kept = {k: v for k, v in row.args.items() if k.startswith(("out_ch_", "out_pg_"))}
    assert kept == _STORE_FIGURES
