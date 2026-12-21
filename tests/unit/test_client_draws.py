"""The knowledge-source clients draw from the upstream budget before each request and
report each answer: one draw ahead of every send, with its method class; the answer's
headers reach the budget, the checked path's included; a refused draw is each client's own
rate-limit error; the chat client's documented rates; a token exchange and the tracker
feed's send draw nothing. Requests go through `httpx.MockTransport`, the budgets through
the unit suite's in-memory store."""

from __future__ import annotations

import ast
import inspect
import time
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest

from server.clients import (
    _vendor,
    gdrive_push,
    google_workspace,
    linear,
    linear_feed,
    notion,
    slack,
    upstream_draw,
)
from server.clients._checked_access import CheckedAccess
from server.clients.connected_oauth import Kind
from server.core import gcra, upstream_budget
from server.core.upstream_budget import BudgetKey
from server.knowledge.app import live_provider_search
from tests.unit.connected_account_fake import checked
from tests.unit.slack_fake import TOKEN, FakeSlack
from tests.unit.upstream_budget_fake import FakeBudgets

_REPO = Path(__file__).resolve().parents[2]
NOTION_ID = "01234567-89ab-cdef-0123-456789abcdef"
DRIVE = "https://www.googleapis.com/drive/v3/files/file"
KEY = BudgetKey("acme", "source:test", "test", "default")
OLDEST = "1733234567.000100"

Events = list[tuple[Any, ...]]


@pytest.fixture
def events(monkeypatch: pytest.MonkeyPatch) -> Events:
    """Each draw (its method class and declared rate), each report (whether the answer was
    a throttle, and the wait it named) and each send, in order."""
    seen: Events = []
    acquire, report = upstream_budget.acquire, upstream_budget.report

    async def drawn(key, n, cls, *, principal, declared=None, within_s=None):
        seen.append(("draw", key.method_class, declared))
        return await acquire(key, n, cls, principal=principal, declared=declared)

    async def reported(key, obs, *, declared=None):
        seen.append(("report", obs.throttled, obs.retry_after_s))
        await report(key, obs, declared=declared)

    monkeypatch.setattr(upstream_budget, "acquire", drawn)
    monkeypatch.setattr(upstream_budget, "report", reported)
    return seen


def _client(events: Events, answer: Callable[[httpx.Request], httpx.Response]) -> httpx.AsyncClient:
    def handle(request: httpx.Request) -> httpx.Response:
        events.append(("send", request.url.host, request.url.path))
        return answer(request)

    return httpx.AsyncClient(transport=httpx.MockTransport(handle))


def _ok(body: Any, **headers: str) -> Callable[[httpx.Request], httpx.Response]:
    return lambda _r: httpx.Response(200, json=body, headers=headers)


def _checked(kind: Kind) -> CheckedAccess:
    return checked(kind, token="secret-checked-token")


def _kinds(events: Events) -> list[str]:
    return [e[0] for e in events]


def _deny(budgets: FakeBudgets, seconds: float = 120.0, method_class: str = "default") -> None:
    key = replace(KEY, method_class=method_class)
    budgets.rows[key] = replace(gcra.EMPTY, paused_until=budgets.now + seconds)


@pytest.fixture
def denying(draw_scope: upstream_draw.DrawScope, upstream_budgets: FakeBudgets) -> FakeBudgets:
    """Every budget of the test's scope refuses past the scope's longest wait."""
    draw_scope.max_wait_s = 1.0
    for method_class in [*slack.METHOD_CLASSES, "default"]:
        _deny(upstream_budgets, method_class=method_class)
    return upstream_budgets


# -- one draw ahead of each request --------------------------------------------------------


async def test_the_page_store_draws_at_its_documented_rate_before_each_request(
    monkeypatch: pytest.MonkeyPatch,
    events: Events,
    draw_scope: upstream_draw.DrawScope,
    upstream_budgets: FakeBudgets,
) -> None:
    monkeypatch.setattr(notion, "get_client", lambda: _client(events, _ok({"id": NOTION_ID})))
    await notion.page("secret-notion-token", NOTION_ID)
    await notion.block("secret-notion-token", NOTION_ID)
    # The second request came within the documented spacing: its first draw was refused
    # and waited out, and it was sent only once granted.
    assert _kinds(events) == ["draw", "send", "draw", "draw", "send"]
    assert events[0] == ("draw", "default", notion.DOCUMENTED)
    assert upstream_budgets.grants(KEY) == 2


async def test_the_tracker_draws_before_each_request_and_reports_a_graphql_rate_limit(
    monkeypatch: pytest.MonkeyPatch, events: Events, draw_scope: upstream_draw.DrawScope
) -> None:
    limited = {"errors": [{"message": "slow down", "extensions": {"code": "RATELIMITED"}}]}
    answers = iter([httpx.Response(200, json={"data": {}}), httpx.Response(400, json=limited)])
    monkeypatch.setattr(linear, "get_client", lambda: _client(events, lambda _r: next(answers)))
    await linear.graphql("lin_api_secretsecret", "{ x }", {}, "probe", max_bytes=4096)
    with pytest.raises(linear.RateLimited):
        await linear.graphql("lin_api_secretsecret", "{ x }", {}, "probe", max_bytes=4096)
    assert _kinds(events) == ["draw", "send", "draw", "send", "report"]
    assert events[-1][1] is True


@pytest.mark.parametrize("call", ["bearer_get", "get_capped", "checked_json", "checked_get"])
async def test_a_vendor_request_draws_first_and_its_headers_reach_the_budget(
    events: Events, draw_scope: upstream_draw.DrawScope, call: str
) -> None:
    client = _client(events, lambda _r: httpx.Response(429, headers={"Retry-After": "7"}))
    access = _checked("gdrive")
    with pytest.raises(_vendor.RateLimited):
        if call == "bearer_get":
            await _vendor.bearer_get(client, DRIVE, "secret-drive-token", "metadata")
        elif call == "get_capped":
            await _vendor.get_capped(client, DRIVE, "secret-drive-token", "file", max_bytes=64)
        elif call == "checked_json":
            await _vendor.request_json(client, "GET", DRIVE, "metadata", checked=access)
        else:
            await _vendor.get_capped(client, DRIVE, access, "file", max_bytes=64)
    assert _kinds(events) == ["draw", "send", "report"]
    assert events[-1][1:] == (True, 7.0)
    assert draw_scope.paused_until is not None


async def test_a_rate_limit_given_as_a_refusal_reports_as_a_429(
    events: Events, draw_scope: upstream_draw.DrawScope
) -> None:
    body = {"error": {"errors": [{"reason": "userRateLimitExceeded"}], "status": "x"}}
    client = _client(events, lambda _r: httpx.Response(403, json=body))
    with pytest.raises(_vendor.RateLimited):
        await _vendor.bearer_get(client, DRIVE, "secret-drive-token", "metadata")
    assert events[-1][:2] == ("report", True)


async def test_a_drive_channel_stop_and_a_directory_read_draw(
    monkeypatch: pytest.MonkeyPatch, events: Events, draw_scope: upstream_draw.DrawScope
) -> None:
    client = _client(events, lambda _r: httpx.Response(204))
    monkeypatch.setattr(gdrive_push, "get_client", lambda: client)
    await gdrive_push.stop("secret-drive-token", {"id": "ch-1", "resource_id": "r-1"})
    assert _kinds(events) == ["draw", "send"]
    events.clear()
    limited = _client(events, lambda _r: httpx.Response(429, headers={"Retry-After": "3"}))
    monkeypatch.setattr(google_workspace, "get_client", lambda: limited)
    with pytest.raises(_vendor.RateLimited):
        await google_workspace._request(
            "GET",
            f"{google_workspace._DIRECTORY}/users/u-1",
            deadline=time.monotonic() + 10,
            max_bytes=4096,
        )
    assert _kinds(events) == ["draw", "send", "report"]


async def test_a_token_exchange_draws_nothing(
    monkeypatch: pytest.MonkeyPatch, events: Events
) -> None:
    # No scope is open: a draw would raise.
    client = _client(events, _ok({"access_token": "t", "token_type": "bearer"}))
    monkeypatch.setattr(google_workspace, "get_client", lambda: client)
    await _vendor.exchange_token(client, "https://oauth2.googleapis.com/token", "token")
    await google_workspace._request(
        "POST",
        google_workspace._TOKEN_URL,
        deadline=time.monotonic() + 10,
        max_bytes=4096,
        data={"grant_type": "x"},
    )
    assert _kinds(events) == ["send", "send"]


async def test_the_tracker_feed_sends_undrawn_with_no_scope(
    monkeypatch: pytest.MonkeyPatch, events: Events
) -> None:
    client = _client(events, _ok({"data": {"issues": {"nodes": []}}}, **{"Retry-After": "9"}))
    monkeypatch.setattr(linear, "get_client", lambda: client)
    data = await linear.graphql_undrawn("lin_api_secretsecret", "{ x }", {}, "feed", max_bytes=64)
    assert data == {"issues": {"nodes": []}}
    assert _kinds(events) == ["send"]
    # The feed client sends through it, so the operator's CLI needs no scope.
    assert "graphql_undrawn(" in inspect.getsource(linear_feed)


# -- a refused draw is the client's rate-limit error --------------------------------------


async def test_a_refused_draw_is_each_clients_rate_limit_error_and_sends_nothing(
    monkeypatch: pytest.MonkeyPatch, events: Events, denying: FakeBudgets
) -> None:
    fake = FakeSlack().install(monkeypatch)
    client = _client(events, _ok({}))
    monkeypatch.setattr(notion, "get_client", lambda: client)
    monkeypatch.setattr(linear, "get_client", lambda: client)
    with pytest.raises(slack.Throttled) as throttled:
        await slack.auth_test(TOKEN)
    assert throttled.value.retry_after_s == 120
    assert isinstance(throttled.value.retry_after_s, int)
    with pytest.raises(_vendor.RateLimited) as limited:
        await notion.page("secret-notion-token", NOTION_ID)
    with pytest.raises(linear.RateLimited) as tracker:
        await linear.graphql("lin_api_secretsecret", "{ x }", {}, "probe", max_bytes=64)
    for e in (throttled.value, limited.value, tracker.value):
        assert isinstance(e.__cause__, upstream_draw.BudgetDenied)
    assert fake.requests == [] and "send" not in _kinds(events)


async def test_a_whole_second_wait_rounds_up(
    monkeypatch: pytest.MonkeyPatch,
    draw_scope: upstream_draw.DrawScope,
    upstream_budgets: FakeBudgets,
) -> None:
    FakeSlack().install(monkeypatch)
    draw_scope.max_wait_s = 0.1
    _deny(upstream_budgets, 2.3, "auth.test")
    with pytest.raises(slack.Throttled) as throttled:
        await slack.auth_test(TOKEN)
    assert throttled.value.retry_after_s == 3


# -- the chat client -----------------------------------------------------------------------


async def test_the_chat_client_draws_each_method_at_its_documented_rate(
    monkeypatch: pytest.MonkeyPatch,
    draw_scope: upstream_draw.DrawScope,
    upstream_budgets: FakeBudgets,
    budget_waits: list[float],
) -> None:
    fake = FakeSlack().install(monkeypatch)
    fake.channel("C0123ABCD", "general")
    fake.messages["C0123ABCD"] = []
    history = replace(KEY, method_class="conversations.history")
    await slack.history(TOKEN, "C0123ABCD", oldest=OLDEST)
    upstream_budgets.advance(1.2)
    await slack.history(TOKEN, "C0123ABCD", oldest=OLDEST)
    assert budget_waits == []
    await slack.history(TOKEN, "C0123ABCD", oldest=OLDEST)
    assert budget_waits == [pytest.approx(1.2)]
    assert upstream_budgets.state(history).declared_rps == pytest.approx(50 / 60)
    assert upstream_budgets.grants(history) == 3


async def test_a_rate_limit_in_a_chat_answer_reports_as_a_429(
    monkeypatch: pytest.MonkeyPatch, events: Events, draw_scope: upstream_draw.DrawScope
) -> None:
    fake = FakeSlack().install(monkeypatch)
    fake.queue(
        "auth.test",
        httpx.Response(
            200, json={"ok": False, "error": "ratelimited"}, headers={"Retry-After": "20"}
        ),
    )
    with pytest.raises(slack.Throttled):
        await slack.auth_test(TOKEN)
    assert [e for e in events if e[0] == "report"] == [("report", True, 20.0)]
    assert draw_scope.paused_until is not None


async def test_a_chat_rate_limit_that_names_no_wait_pauses_the_method_for_a_minute(
    monkeypatch: pytest.MonkeyPatch,
    events: Events,
    draw_scope: upstream_draw.DrawScope,
    upstream_budgets: FakeBudgets,
) -> None:
    fake = FakeSlack().install(monkeypatch)
    fake.queue("auth.test", httpx.Response(429))
    with pytest.raises(slack.Throttled) as throttled:
        await slack.auth_test(TOKEN)
    assert throttled.value.retry_after_s == 60
    assert [e for e in events if e[0] == "report"] == [("report", True, 60.0)]
    assert upstream_budgets.paused(replace(KEY, method_class="auth.test")) == pytest.approx(60)


def test_the_per_process_pacing_is_gone() -> None:
    assert not hasattr(slack, "_NEXT_AT")
    assert not hasattr(slack, "_pace")
    assert not hasattr(notion, "_next_request_at")


def test_slack_method_classes_cover_call_sites() -> None:
    tree = ast.parse((_REPO / "server/clients/slack.py").read_text())
    methods: set[str] = set()
    for fn in ast.walk(tree):
        # `_page` passes its own method on to `_call`.
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef) or fn.name == "_page":
            continue
        for node in ast.walk(fn):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id in {"_call", "_page"}
            ):
                method = node.args[1]
                assert isinstance(method, ast.Constant), f"line {node.lineno} names no method"
                methods.add(method.value)
    assert methods == slack.METHOD_CLASSES


# -- live provider search ------------------------------------------------------------------


async def test_live_page_store_search_draws_at_the_documented_rate_with_no_pace(
    monkeypatch: pytest.MonkeyPatch, events: Events
) -> None:
    client = _client(events, _ok({"results": []}))
    monkeypatch.setattr(live_provider_search, "get_client", lambda: client)
    with upstream_draw.scope(
        "acme", "live", credential_id="source:s-1", upstream="notion", principal="alice"
    ):
        await live_provider_search._notion_json(
            _checked("notion"), "POST", "/search", json={"query": "x"}
        )
    assert _kinds(events) == ["draw", "send"]
    assert events[0] == ("draw", "default", notion.DOCUMENTED)
    assert not hasattr(notion, "_pace")
