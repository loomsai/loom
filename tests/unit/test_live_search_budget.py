"""A live search of a connected source draws its native calls, and the renewal of its hits,
from the source's upstream budget as a live caller, inside the scope the broker opens for
its leg and no longer than the leg's deadline; a budget that refuses past that deadline
leaves the upstream unasked."""

from __future__ import annotations

import time
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

import httpx
import pytest

from server.clients import upstream_draw
from server.core import gcra
from server.core.upstream_budget import BudgetKey, Declared
from server.knowledge.app import live_provider_search, live_search, source_draw
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.live.app import broker
from server.live.domain.model import LegResult
from tests.fixtures.live.registrations import reach
from tests.unit.connected_account_fake import Account, connect
from tests.unit.upstream_budget_fake import FakeBudgets

PAGE = "12345678-1234-1234-1234-123456789abc"
SOURCE = KnowledgeSource(
    org="acme",
    namespace="ns",
    name="docs",
    kind="notion",
    source_id="s-1",
    credential_mode="connected",
    access=MIRRORED_ACCESS,
    owner_subject="asker@example.com",
    connection_id="conn-1",
    items=[{"type": "page", "id": PAGE}],
)
KEY = BudgetKey("acme", "connection:conn-1", "notion", "default")


@dataclass(frozen=True)
class Sent:
    """One request the search sent, with the draw scope it went out in."""

    path: str
    cls: str
    deadline: float | None
    credential_id: str
    upstream: str
    principal: str
    declared: Mapping[str, Declared]


@pytest.fixture
def drops() -> list[httpx.TransportError]:
    """What the provider's next requests fail with, in order, before it answers."""
    return []


@pytest.fixture
def seen(monkeypatch: pytest.MonkeyPatch, drops: list[httpx.TransportError]) -> list[Sent]:
    sent: list[Sent] = []

    def handle(request: httpx.Request) -> httpx.Response:
        s = upstream_draw.current()
        assert s is not None, "an upstream request outside a draw scope"
        sent.append(
            Sent(
                request.url.path,
                s.cls,
                s.deadline,
                s.credential_id,
                s.upstream,
                s.principal,
                s.declared,
            )
        )
        if drops:
            raise drops.pop(0)
        return httpx.Response(200, json={"results": [], "has_more": False})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(live_provider_search, "get_client", lambda: client)
    connect(monkeypatch, SOURCE)
    return sent


async def _search(
    deadline: float, source: KnowledgeSource = SOURCE
) -> tuple[LegResult, dict[str, live_search.Contribution]]:
    parts: dict[str, live_search.Contribution] = {}
    ask = live_search._Ask(source, 3)
    runner = live_search._connected_runner("acme", ask, deadline, parts)
    [result] = await broker.run([live_search._leg(ask, "plan", runner)], deadline, reach())
    return result, parts


async def test_the_leg_draws_on_the_sources_sync_key_within_its_deadline(
    seen: list[Sent],
) -> None:
    deadline = time.monotonic() + 30
    result, parts = await _search(deadline)
    assert result.state == "searched" and parts[result.id].hits == ()
    [sent] = seen
    assert (sent.path, sent.cls) == ("/v1/search", "live")
    assert (sent.credential_id, sent.upstream) == source_draw.key_parts(SOURCE)
    assert sent.principal == reach().principal
    assert sent.deadline is not None and sent.deadline <= deadline
    # The leg's contribution renews as the principal its leg drew as.
    assert parts[result.id].principal == reach().principal


async def test_a_denied_draw_leaves_zero_upstream_requests(
    seen: list[Sent], upstream_budgets: FakeBudgets
) -> None:
    upstream_budgets.rows[KEY] = replace(gcra.EMPTY, paused_until=upstream_budgets.now + 60)
    result, parts = await _search(time.monotonic() + 5)
    # The leg reads rate limited with the budget's wait, says nothing of the source's
    # health, and sent nothing.
    assert result.state == "rate_limited"
    assert result.retry_after_s == pytest.approx(60, abs=1)
    assert result.stats is not None and result.stats.upstream_calls == 0
    assert broker._breaker(live_search._registration(SOURCE)).state == "CLOSED"
    assert seen == [] and parts == {}


async def test_a_dropped_connection_runs_the_search_once_more(
    seen: list[Sent], drops: list[httpx.TransportError]
) -> None:
    """The client raises its own error from the dropped connection, and the leg still
    runs once more, drawing again."""
    drops.append(httpx.ConnectError("connection reset by peer"))
    result, parts = await _search(time.monotonic() + 30)
    assert result.state == "searched" and result.id in parts
    assert [s.path for s in seen] == ["/v1/search", "/v1/search"]
    assert result.stats is not None and result.stats.upstream_calls == 2


async def test_a_timed_out_search_is_not_run_again(
    seen: list[Sent], drops: list[httpx.TransportError]
) -> None:
    drops.append(httpx.ReadTimeout("no answer"))
    result, parts = await _search(time.monotonic() + 30)
    assert (result.state, result.reason) == ("unavailable", "upstream_error")
    assert len(seen) == 1 and parts == {}


async def test_the_renewal_of_a_hit_draws_on_its_legs_budget(seen: list[Sent]) -> None:
    hit = live_provider_search.LiveProviderHit(
        PAGE, "Plan", "https://notion.example.com/plan", "notion"
    )
    authority: Any = Account(SOURCE)
    part = live_search.Contribution(authority, (hit,), None, "live:ns/docs", principal="p-renewal")
    deadline = time.monotonic() + 30
    result = live_search.LiveResult((part,), deadline)
    # The page is gone from the fake: the renewal answers False, and raised nothing.
    assert await result._renew(part) is False
    [sent] = seen
    assert sent.path == f"/v1/pages/{PAGE}"
    assert (sent.cls, sent.principal, sent.deadline) == ("live", "p-renewal", deadline)
    assert (sent.credential_id, sent.upstream) == source_draw.key_parts(SOURCE)


async def test_an_upstream_rate_limit_answer_reads_rate_limited(
    seen: list[Sent], monkeypatch: pytest.MonkeyPatch, upstream_budgets: FakeBudgets
) -> None:
    """A 429 reads as the leg's rate limit, never as a search with no hits, and pauses
    the budget the leg drew on."""

    def handle(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, headers={"Retry-After": "30"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(live_provider_search, "get_client", lambda: client)
    result, parts = await _search(time.monotonic() + 5)
    assert result.state == "rate_limited" and parts == {}
    assert upstream_budgets.paused(KEY) == pytest.approx(30, abs=1)


async def test_a_leg_and_its_renewal_draw_at_the_rate_the_admin_declared(
    seen: list[Sent], upstream_budgets: FakeBudgets, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A live leg carries its source's declared rate into its scope, so the budget keeps
    that rate rather than the client's documented one, and so does the renewal of its
    hits."""
    declared = replace(SOURCE, rate_budget={"declared_rps": 0.5})
    connect(monkeypatch, declared)
    result, _parts = await _search(time.monotonic() + 30, declared)
    assert result.state == "searched"
    assert upstream_budgets.state(KEY).declared_rps == 0.5
    hit = live_provider_search.LiveProviderHit(
        PAGE, "Plan", "https://notion.example.com/plan", "notion"
    )
    authority: Any = Account(declared)
    part = live_search.Contribution(authority, (hit,), None, "live:ns/docs", principal="p")
    await live_search.LiveResult((part,), time.monotonic() + 30)._renew(part)
    assert [s.declared for s in seen] == [{"default": Declared(0.5)}] * 2
    assert upstream_budgets.state(KEY).declared_rps == 0.5
