"""A transient failure of an upstream is never evidence that a document is gone: each
native lookup that can retire a copy, asked about a document while its upstream answers
a 5xx, a 429, a 403 or not at all, answers anything but gone. A rate limit or a refused
credential may end the turn instead, which retires nothing either."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Any

import httpx
import pytest

from server.clients import gdrive, linear, notion, slack, upstream_draw
from server.knowledge.app import source_sync, source_sync_linear, source_sync_notion
from server.knowledge.app import source_sync_slack as slack_sync

KEY = "lin_api_unit-test-key"
DOCUMENT = "00000000-0000-4000-8000-000000000001"
PROJECT = "0b6d7a52-1c1e-4c2b-9a4e-5d0f3b1e2a01"
CHANNEL, TS = "C0123456789", "1700000000.000100"
# Each failure an upstream may answer with while the document is still there.
FAULTS = [500, 502, 503, 429, "timeout", 403]
# What the turn may raise for a fault instead of answering: a rate limit or a refusal.
_ENDS_TURN = (slack.Throttled, slack.CredentialRefused)


@pytest.fixture(autouse=True)
def _no_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    """No scope's budget is open here: every draw passes, and nothing is reported."""

    async def free(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(upstream_draw, "draw", free)
    monkeypatch.setattr(upstream_draw, "observed", free)


def _client(fault: int | str) -> httpx.AsyncClient:
    def answer(request: httpx.Request) -> httpx.Response:
        if fault == "timeout":
            raise httpx.ReadTimeout("timed out", request=request)
        assert isinstance(fault, int)
        return httpx.Response(fault, json={"message": "unavailable"})

    return httpx.AsyncClient(transport=httpx.MockTransport(answer))


async def _linear() -> Any:
    result = source_sync.TurnResult()
    return await source_sync_linear._document_gone(KEY, DOCUMENT, {PROJECT}, result)


async def _gdrive() -> Any:
    listing: Any = None  # read only after an answer
    return await source_sync.file_gone("a-token", "file-0001", listing, source_sync.TurnResult())


async def _notion() -> Any:
    turn: Any = SimpleNamespace(token="a-token", result=source_sync.TurnResult())
    return await source_sync_notion._lookup(turn, DOCUMENT)


async def _slack_channel() -> Any:
    turn: Any = SimpleNamespace(
        token="xoxb-a-token", floor=lambda channel: datetime(2026, 1, 1, tzinfo=UTC)
    )
    return await slack_sync._channel_gone(turn, CHANNEL)


async def _slack_thread() -> Any:
    return await slack_sync._thread_gone("xoxb-a-token", CHANNEL, TS)


# Each lookup, the client module it reads through, and the answers that say gone.
LOOKUPS: dict[str, tuple[Callable[[], Awaitable[Any]], Any, Callable[[Any], bool]]] = {
    "linear": (_linear, linear, lambda answer: answer is True),
    "gdrive": (_gdrive, gdrive, lambda answer: answer is True),
    "notion": (_notion, notion, lambda answer: answer is True),
    "slack_channel": (_slack_channel, slack, lambda answer: bool(answer)),
    "slack_thread": (_slack_thread, slack, lambda answer: answer in ("absent", "tombstone")),
}


@pytest.mark.parametrize("fault", FAULTS)
@pytest.mark.parametrize("lookup", sorted(LOOKUPS))
def test_a_transient_failure_never_reads_as_gone(
    lookup: str, fault: int | str, monkeypatch: pytest.MonkeyPatch
) -> None:
    run, client_module, gone = LOOKUPS[lookup]
    client = _client(fault)
    monkeypatch.setattr(client_module, "get_client", lambda: client)
    try:
        answer = asyncio.run(run())
    except _ENDS_TURN:
        return
    assert not gone(answer), f"{lookup} read a {fault} as gone: {answer!r}"
