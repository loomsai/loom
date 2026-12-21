"""Every provider call ends within one wall-clock retry budget: the budget covers the
fallback model, a Retry-After within it is waited out and one past it ends the call at
once, a read timeout is resent once, and an attempt in flight is never cut. Time is a
manual clock; the provider is an httpx.MockTransport. No network."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest

from server.clients import _retry
from server.core.errors import ProviderUnavailableError
from server.llm import openai as oa
from server.llm.fallback import FallbackLLMClient
from server.llm.local import LocalLLMClient
from server.settings import settings
from tests.unit.clock_fake import ManualClock

URL = "https://models.example/v1/chat"
_OK = {
    "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 7, "completion_tokens": 1},
}

Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    clock = ManualClock(t=1000.0)
    monkeypatch.setattr(_retry, "_now", clock.monotonic)
    monkeypatch.setattr(_retry, "_sleep", clock.async_sleep)
    return clock


@pytest.fixture
def outcomes(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    from server.observability import metrics

    seen: list[tuple[str, str]] = []
    monkeypatch.setattr(metrics, "record_provider_retry", lambda u, o: seen.append((u, o)))
    return seen


def _client(handler: Handler) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _replies(*replies: httpx.Response | Exception) -> tuple[Handler, list[float]]:
    """A provider that answers `replies` in turn and logs the clock at each request."""
    queue = list(replies)
    sent: list[float] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(_retry._now())
        reply = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(reply, Exception):
            raise reply
        return reply

    return handler, sent


async def _call(handler: Handler, *, total_s: float = 120.0, upstream: str = "acme") -> int:
    async with _client(handler) as client:
        async for attempt in _retry.retrying(total_s=total_s, upstream=upstream):
            with attempt:
                r = await client.post(URL)
                r.raise_for_status()
                return r.status_code
    raise AssertionError("the retry loop ended without an answer")


@pytest.fixture
def no_floor(monkeypatch: pytest.MonkeyPatch) -> None:
    """The share out of the way, so the deadline alone ends the retries."""
    monkeypatch.setattr(_retry, "RETRY_FLOOR", 10**6)


def _local(monkeypatch: pytest.MonkeyPatch, handler: Handler) -> list[str]:
    seen: list[str] = []

    def logged(request: httpx.Request) -> httpx.Response:
        seen.append(request.content.decode())
        return handler(request)

    client = _client(logged)
    monkeypatch.setattr(oa, "_http_client", lambda: client)
    monkeypatch.setattr(settings, "local_llm_base_url", "http://models.example/v1")
    return seen


async def test_503_forever_ends_within_total(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock, no_floor: None
) -> None:
    monkeypatch.setattr(settings, "llm_retry_total_s", 120.0)
    handler, sent = _replies(httpx.Response(503))
    asked = _local(monkeypatch, handler)
    fallback = FallbackLLMClient(LocalLLMClient("primary"), LocalLLMClient("secondary"))
    with pytest.raises(ProviderUnavailableError):
        await fallback.complete("s", "u", max_tokens=10)
    primary = [t for t, body in zip(sent, asked, strict=True) if '"primary"' in body]
    secondary = [t for t, body in zip(sent, asked, strict=True) if '"secondary"' in body]
    # The primary has half the budget; the secondary answers within the rest.
    assert primary and max(primary) - 1000.0 < 60.0
    assert secondary and clock.t - 1000.0 <= 120.0
    assert fallback.fallbacks == 1


async def test_retry_after_past_budget_ends_at_once(
    clock: ManualClock, outcomes: list[tuple[str, str]]
) -> None:
    handler, sent = _replies(httpx.Response(429, headers={"Retry-After": "600"}))
    with pytest.raises(httpx.HTTPStatusError):
        await _call(handler, total_s=120.0)
    assert len(sent) == 1 and clock.sleeps == []
    assert outcomes == [("acme", "budget_spent")]


async def test_retry_after_past_budget_is_provider_unavailable(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    handler, sent = _replies(httpx.Response(429, headers={"Retry-After": "600"}))
    _local(monkeypatch, handler)
    with pytest.raises(ProviderUnavailableError) as raised:
        await LocalLLMClient("stub").complete("s", "u", max_tokens=10)
    assert raised.value.code == "PROVIDER_UNAVAILABLE" and len(sent) == 1
    assert clock.sleeps == []


async def test_retry_after_within_budget_is_honoured(
    clock: ManualClock, outcomes: list[tuple[str, str]]
) -> None:
    handler, sent = _replies(
        httpx.Response(429, headers={"Retry-After": "7"}), httpx.Response(200, json=_OK)
    )
    assert await _call(handler) == 200
    assert clock.sleeps == [7.0] and sent == [1000.0, 1007.0]
    assert outcomes == [("acme", "sent")]


async def test_an_http_date_retry_after_is_read(clock: ManualClock) -> None:
    when = "Wed, 21 Oct 2026 07:28:30 GMT"
    told = "Wed, 21 Oct 2026 07:28:00 GMT"
    handler, _ = _replies(
        httpx.Response(503, headers={"Retry-After": when, "Date": told}),
        httpx.Response(200, json=_OK),
    )
    assert await _call(handler) == 200
    assert clock.sleeps == [30.0]


async def test_the_backoff_doubles_from_half_a_second_to_a_sixth_of_the_budget(
    clock: ManualClock, no_floor: None
) -> None:
    handler, _ = _replies(httpx.Response(502))
    with pytest.raises(httpx.HTTPStatusError):
        await _call(handler, total_s=30.0)
    assert clock.sleeps == [0.5, 1.0, 2.0, 4.0, 5.0, 5.0, 5.0, 5.0]
    assert clock.t - 1000.0 <= 30.0


async def test_read_timeout_resends_once(clock: ManualClock) -> None:
    timeout = httpx.ReadTimeout("read timed out")
    handler, sent = _replies(timeout, timeout, httpx.Response(200, json=_OK))
    with pytest.raises(httpx.ReadTimeout):
        await _call(handler)
    assert len(sent) == 2


async def test_a_read_timeout_then_another_failure_still_retries(clock: ManualClock) -> None:
    handler, sent = _replies(
        httpx.ReadTimeout("read timed out"), httpx.Response(503), httpx.Response(200, json=_OK)
    )
    assert await _call(handler) == 200
    assert len(sent) == 3


async def test_nested_budget_takes_the_earlier_deadline(clock: ManualClock, no_floor: None) -> None:
    handler, sent = _replies(httpx.Response(503))
    with _retry.call_budget(10.0) as deadline, pytest.raises(httpx.HTTPStatusError):
        await _call(handler, total_s=60.0)
    assert deadline == 1010.0 and max(sent) < 1010.0 and clock.t <= 1010.0


def test_an_inner_budget_never_outlasts_the_outer(clock: ManualClock) -> None:
    with _retry.call_budget(10.0) as outer:
        with _retry.call_budget(60.0) as inner:
            assert inner == outer == 1010.0
        with _retry.call_budget(4.0) as inner:
            assert inner == 1004.0
        assert _retry._DEADLINE.get() == outer  # the inner budget ends with its block
        clock.t = 1004.0
        assert _retry.spent(inner) and not _retry.spent(outer)
    assert _retry._DEADLINE.get() is None


async def test_attempt_in_flight_not_cut(clock: ManualClock) -> None:
    def slow(request: httpx.Request) -> httpx.Response:
        clock.advance(30.0)
        return httpx.Response(200, json=_OK)

    with _retry.call_budget(5.0):
        assert await _call(slow, total_s=5.0) == 200
    assert clock.t == 1030.0


async def test_secondary_skipped_when_budget_spent(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    monkeypatch.setattr(settings, "llm_retry_total_s", 120.0)

    class _Spent:
        provider, model = "acme", "primary"

        async def complete(self, *a: Any, **k: Any) -> Any:
            clock.advance(130.0)  # one attempt longer than the whole budget
            raise ProviderUnavailableError("down", provider="acme", model="primary")

    class _Never:
        provider, model = "acme", "secondary"
        calls = 0

        async def complete(self, *a: Any, **k: Any) -> Any:
            _Never.calls += 1
            raise AssertionError("the secondary is not asked once the budget is spent")

    primary = _Spent()
    with pytest.raises(ProviderUnavailableError) as raised:
        await FallbackLLMClient(primary, _Never()).complete("s", "u")  # type: ignore[arg-type]
    assert raised.value.message == "down" and _Never.calls == 0


@pytest.mark.parametrize("secondary_reply", [200, 503])
async def test_a_primary_timeout_past_the_budget_still_hands_over(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock, no_floor: None, secondary_reply: int
) -> None:
    # The default attempt timeout (300 s) outlasts the budget (120 s): a primary that never
    # answers spends it in one attempt, and the secondary still gets one attempt, no retry.
    monkeypatch.setattr(settings, "llm_retry_total_s", 120.0)
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append("primary" if '"primary"' in request.content.decode() else "secondary")
        if asked[-1] == "primary":
            clock.advance(300.0)
            raise httpx.ReadTimeout("read timed out")
        return httpx.Response(secondary_reply, json=_OK)

    _local(monkeypatch, handler)
    fallback = FallbackLLMClient(LocalLLMClient("primary"), LocalLLMClient("secondary"))
    if secondary_reply == 200:
        assert (await fallback.complete("s", "u", max_tokens=10)).model == "secondary"
    else:
        with pytest.raises(ProviderUnavailableError):
            await fallback.complete("s", "u", max_tokens=10)
    assert asked == ["primary", "secondary"] and fallback.fallbacks == 1


@pytest.mark.parametrize("total_s", [0.0, -1.0, float("inf"), float("nan")])
def test_a_budget_that_is_not_a_positive_finite_number_is_refused(total_s: float) -> None:
    with pytest.raises(ValueError):
        _retry.retrying(total_s=total_s, upstream="acme")
    with pytest.raises(ValueError), _retry.call_budget(total_s):
        pass
