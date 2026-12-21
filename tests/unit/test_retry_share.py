"""Retries one process sends to one provider stay within max(3,
upstream_retry_budget_ratio × first attempts) over every 60 s window; past it the call
fails RETRY_BUDGET_EXHAUSTED, its last failure the cause, and no retry is sent. Time is
a manual clock; the provider is an httpx.MockTransport. No network."""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from server.clients import _retry
from server.core.diagnostics import public_log
from server.core.errors import RetryBudgetExhaustedError, error_class
from server.llm import openai as oa
from server.llm import traits
from server.llm.local import LocalLLMClient
from server.observability import metrics
from server.settings import Settings, settings
from server.settings._live import coerce
from tests.unit.clock_fake import ManualClock
from tests.unit.not_public import NOT_PUBLIC, NotPublic, not_public, unfiltered_lines

URL = "https://models.example/v1/chat"
_OK = {
    "choices": [{"message": {"content": "ok"}, "finish_reason": "stop"}],
    "usage": {"prompt_tokens": 7, "completion_tokens": 1},
}


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> ManualClock:
    """A clock only the test moves: a backoff waits no time."""
    clock = ManualClock(t=1000.0)

    async def no_wait(seconds: float) -> None:
        clock.sleeps.append(seconds)

    monkeypatch.setattr(_retry, "_now", clock.monotonic)
    monkeypatch.setattr(_retry, "_sleep", no_wait)
    monkeypatch.setattr(settings, "upstream_retry_budget_ratio", 0.1)
    return clock


class _FailsOnce:
    """A provider that answers each call's first request 503 and its retry 200, and
    logs every request it receives."""

    def __init__(self) -> None:
        self.requests = 0
        self._failed = False

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        self._failed = not self._failed
        return httpx.Response(503) if self._failed else httpx.Response(200, json=_OK)

    def next_call(self) -> None:
        self._failed = False


async def _call(provider: _FailsOnce, upstream: str = "acme") -> None:
    provider.next_call()
    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        async for attempt in _retry.retrying(total_s=120.0, upstream=upstream):
            with attempt:
                (await client.post(URL)).raise_for_status()


async def _calls_at(provider: _FailsOnce, times: list[float], clock: ManualClock) -> list[Any]:
    """One call at each time; what each raised, None for an answer."""
    raised: list[Any] = []
    for t in times:
        clock.t = t
        try:
            await _call(provider)
            raised.append(None)
        except RetryBudgetExhaustedError as e:
            raised.append(e)
    return raised


class _Recorder:
    """The provider retries counter: the attributes of each count, or an exporter that
    fails."""

    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        self.fail = fail

    def add(self, value: float, attributes: dict[str, Any] | None = None) -> None:
        if self.fail:
            raise RuntimeError("exporter down")
        self.calls.append(dict(attributes or {}))


async def test_share_bounds_retries_per_window(clock: ManualClock) -> None:
    provider = _FailsOnce()
    raised = await _calls_at(provider, [1000.0 + i * 0.3 for i in range(200)], clock)
    refused = [e for e in raised if e is not None]
    retries = provider.requests - 200
    assert retries == 200 - len(refused) == 20  # max(3, 0.1 × 200)
    for e in refused:
        assert e.code == "RETRY_BUDGET_EXHAUSTED" and e.status_code == 503
        assert isinstance(e.__cause__, httpx.HTTPStatusError)
        assert e.__cause__.response.status_code == 503


async def test_retry_floor_low_volume(clock: ManualClock) -> None:
    provider = _FailsOnce()
    raised = await _calls_at(provider, [1000.0, 1020.0, 1040.0, 1050.0], clock)
    assert raised[:3] == [None, None, None] and isinstance(raised[3], RetryBudgetExhaustedError)
    assert provider.requests == 4 + 3


async def test_refusal_says_when(clock: ManualClock) -> None:
    provider = _FailsOnce()
    *_, refused = await _calls_at(provider, [1000.0, 1000.0, 1000.0, 1045.0], clock)
    assert isinstance(refused, RetryBudgetExhaustedError)
    detail = refused.to_detail()
    assert detail["retry_after_s"] == 15 and detail["provider"] == "acme"
    assert refused.message.endswith("try again in 15 s")
    assert refused.headers() == {"Retry-After": "15"}
    assert error_class(refused.code, refused.status_code) == ("dependency", True)


def _takes(upstream: str, n: int) -> list[bool]:
    """Whether each of `n` retries to `upstream` in a row fits its share."""
    return [_retry.take_retry(upstream) is not None for _ in range(n)]


def test_the_wait_is_at_least_a_second_and_at_most_the_window(clock: ManualClock) -> None:
    assert _retry.retry_wait_s("acme") == 1  # no retry counted
    assert _retry.take_retry("acme") == 1000
    clock.t = 1059.9
    assert _retry.retry_wait_s("acme") == 1
    clock.t = 1000.0
    assert _retry.retry_wait_s("acme") == 60


def test_share_window_slides(clock: ManualClock) -> None:
    for _ in range(100):
        _retry.note_first("acme")
    assert _takes("acme", 11) == [True] * 10 + [False]
    clock.t = 1059.9
    assert _takes("acme", 1) == [False]
    clock.t = 1061.0  # the first attempts and the retries of t=1000 have left
    assert _takes("acme", 4) == [True] * 3 + [False]


def test_share_per_upstream(clock: ManualClock) -> None:
    assert _takes("provider-a", 4) == [True] * 3 + [False]
    assert _takes("provider-b", 3) == [True] * 3


async def test_ratio_zero_never_retries(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock, caplog: pytest.LogCaptureFixture
) -> None:
    """Retries off: the failure itself ends the call, so a provider client raises
    PROVIDER_UNAVAILABLE, with no Retry-After to resend by and no share warning."""
    monkeypatch.setattr(settings, "upstream_retry_budget_ratio", 0.0)
    recorder = _Recorder()
    monkeypatch.setattr(metrics, "_provider_retries", recorder)
    provider = _FailsOnce()
    with caplog.at_level(logging.WARNING, logger="server.clients._retry"):
        for _ in range(5):
            with pytest.raises(httpx.HTTPStatusError):
                await _call(provider)
    assert provider.requests == 5 and clock.sleeps == []
    assert recorder.calls == []
    assert not [r for r in caplog.records if r.name == "server.clients._retry"]


async def test_a_retry_cancelled_in_its_wait_is_given_back(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    """A caller's own timeout that ends the call during a retry's wait leaves the share
    and the metric as they were: that retry was never sent."""
    recorder = _Recorder()
    monkeypatch.setattr(metrics, "_provider_retries", recorder)

    async def never_ends(seconds: float) -> None:
        await asyncio.Event().wait()

    monkeypatch.setattr(_retry, "_sleep", never_ends)
    provider = _FailsOnce()
    with pytest.raises(TimeoutError):
        await asyncio.wait_for(_call(provider), timeout=0.05)
    assert provider.requests == 1
    assert _retry._SHARES["acme"].sums() == (1, 0) and recorder.calls == []


@pytest.mark.parametrize(
    ("name", "good", "bad"),
    [
        ("upstream_retry_budget_ratio", [0, 0.1, 0.5], [-0.1, 0.6]),
        ("llm_retry_total_s", [1, 120, 3600], [0, 0.5, 3601]),
        ("embedding_retry_total_s", [1, 60, 3600], [0, 3601]),
    ],
)
def test_ratio_bounds(name: str, good: list[float], bad: list[float]) -> None:
    for value in good:
        assert coerce(Settings, name, value) == value
    for value in bad:
        with pytest.raises(ValidationError):
            coerce(Settings, name, value)


async def test_negotiation_resend_not_counted(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    refusal = {"error": {"message": "Unsupported parameter: 'temperature'", "param": "temperature"}}
    replies = [httpx.Response(400, json=refusal), httpx.Response(200, json=_OK)]
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda r: replies.pop(0)))
    traits.reset_for_tests()
    monkeypatch.setattr(oa, "_http_client", lambda: client)
    monkeypatch.setattr(settings, "local_llm_base_url", "http://models.example/v1")
    result = await LocalLLMClient("negotiating").complete("s", "u", max_tokens=10, temperature=0.2)
    assert result.text == "ok" and replies == []
    assert _retry._SHARES["local"].sums() == (1, 0)  # one first attempt, no retry


def test_share_table_bounded(clock: ManualClock) -> None:
    for i in range(100):
        _retry.note_first(f"provider-{i}")
    assert len(_retry._SHARES) == _retry._MAX_UPSTREAMS
    assert "provider-99" in _retry._SHARES and "provider-0" not in _retry._SHARES


def test_a_refusal_warns_once_a_minute(
    clock: ManualClock, caplog: pytest.LogCaptureFixture
) -> None:
    assert _takes("acme", 3) == [True] * 3
    with caplog.at_level(logging.WARNING, logger="server.clients._retry"):
        assert _takes("acme", 2) == [False] * 2
        clock.t = 1059.0
        assert _takes("acme", 1) == [False]
        clock.t = 1060.0
        assert _takes("acme", 1) == [True]  # the window slid past the first three
    warned = [r.getMessage() for r in caplog.records]
    assert warned == [
        "provider retries: acme past its retry share (3 retries, 0 first attempts in 60 s)"
    ]


@pytest.mark.parametrize("kind", NOT_PUBLIC)
def test_a_refusal_where_diagnostics_are_not_public_takes_no_minute(
    clock: ManualClock,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    kind: NotPublic,
) -> None:
    """A retry past the share under private work, or later in a marked request, writes no
    line and takes no minute of the warning: the next refusal of an ordinary request
    warns."""
    caplog.handler.addFilter(public_log)  # as the server's logging config installs it
    lines = unfiltered_lines(monkeypatch, _retry.log)  # what caplog's filter would hide
    assert _takes("acme", 3) == [True] * 3
    with caplog.at_level(logging.WARNING, logger="server.clients._retry"):
        with not_public(kind):
            assert _takes("acme", 1) == [False]
        assert lines == []
        assert _takes("acme", 1) == [False]
    assert [r.getMessage() for r in caplog.records] == [
        "provider retries: acme past its retry share (3 retries, 0 first attempts in 60 s)"
    ]


async def test_retry_metric_labels_closed(
    monkeypatch: pytest.MonkeyPatch, clock: ManualClock
) -> None:
    recorder = _Recorder()
    monkeypatch.setattr(metrics, "_provider_retries", recorder)
    provider = _FailsOnce()
    await _calls_at(provider, [1000.0, 1000.0, 1000.0, 1000.0], clock)
    assert {frozenset(c) for c in recorder.calls} == {frozenset({"upstream", "outcome"})}
    assert [c["outcome"] for c in recorder.calls] == ["sent"] * 3 + ["share_exhausted"]
    assert {c["outcome"] for c in recorder.calls} <= set(_retry.RetryOutcome.__args__)  # type: ignore[attr-defined]
    monkeypatch.setattr(metrics, "_provider_retries", _Recorder(fail=True))
    metrics.record_provider_retry("acme", "sent")  # never raises
