"""Drive channel requests use the provider API and bounded complete corpora."""

from __future__ import annotations

from unittest.mock import AsyncMock

import httpx
import pytest

from server.clients import _http
from server.clients import gdrive_push as client
from server.clients._vendor import VendorError

pytestmark = pytest.mark.usefixtures("draw_scope")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result,expected", [({}, set()), ({"drives": [{"id": "drive"}]}, {"drive"})]
)
async def test_complete_memberships_include_empty_account(
    monkeypatch: pytest.MonkeyPatch, result: dict, expected: set
) -> None:
    monkeypatch.setattr(client, "bearer_get", AsyncMock(return_value=result))
    assert await client.member_drives("token") == expected


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "result",
    [
        {"nextPageToken": "more"},
        {"drives": [{"id": str(i)} for i in range(20)]},
        {"drives": [{}]},
        {"drives": "wrong"},
    ],
)
async def test_incomplete_or_over_limit_memberships_refuse(
    monkeypatch: pytest.MonkeyPatch, result: dict
) -> None:
    monkeypatch.setattr(client, "bearer_get", AsyncMock(return_value=result))
    with pytest.raises(VendorError):
        await client.member_drives("token")


@pytest.mark.asyncio
async def test_shared_drive_cursor_and_watch_name_same_corpus(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(client.time, "time", lambda: 1000)
    cursor = AsyncMock(return_value={"startPageToken": "cursor"})
    watch = AsyncMock(
        return_value={"id": "channel", "resourceId": "resource", "expiration": "2000000"}
    )
    monkeypatch.setattr(client, "bearer_get", cursor)
    monkeypatch.setattr(client, "request_json", watch)
    result = await client.watch(
        "token",
        channel_id="channel",
        channel_token="proof",
        address="https://loom.example/hook",
        drive_id="drive",
    )
    assert cursor.call_args.kwargs["params"]["driveId"] == "drive"
    assert watch.call_args.kwargs["params"]["driveId"] == "drive"
    assert watch.call_args.kwargs["params"]["pageToken"] == "cursor"
    assert watch.call_args.kwargs["json"]["token"] == "proof"
    assert result["resource_id"] == "resource" and result["expiration"] == 2000


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "response",
    [
        {"id": "other", "resourceId": "resource", "expiration": "2000000"},
        {"id": "channel", "expiration": "2000000"},
        {"id": "channel", "resourceId": "resource", "expiration": "bad"},
    ],
)
async def test_watch_response_must_bind_requested_channel(
    monkeypatch: pytest.MonkeyPatch, response: dict
) -> None:
    monkeypatch.setattr(client.time, "time", lambda: 1000)
    monkeypatch.setattr(client, "bearer_get", AsyncMock(return_value={"startPageToken": "cursor"}))
    monkeypatch.setattr(client, "request_json", AsyncMock(return_value=response))
    with pytest.raises(VendorError):
        await client.watch(
            "token",
            channel_id="channel",
            channel_token="proof",
            address="https://loom.example/hook",
            drive_id="",
        )


@pytest.mark.asyncio
async def test_a_stop_answered_a_redirect_is_the_vendor_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when stopping a channel, answered a redirect to another host, sends a
    request there or reads the redirect as a stopped channel."""
    seen: list[httpx.Request] = []

    def answer(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if len(seen) == 1:
            return httpx.Response(302, headers={"Location": "https://elsewhere.example/stop"})
        return httpx.Response(204)

    async with _http._build(transport=httpx.MockTransport(answer)) as http:
        monkeypatch.setattr(client, "get_client", lambda: http)
        with pytest.raises(VendorError, match="^stop push channel: http_302$") as refused:
            await client.stop("token", {"id": "channel", "resource_id": "resource"})
    assert refused.value.status == 302
    assert [str(r.url) for r in seen] == ["https://www.googleapis.com/drive/v3/channels/stop"]
