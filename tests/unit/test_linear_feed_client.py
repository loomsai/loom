"""Linear feed requests carry ids as variables and never accept partial or redirected pages."""

import json
from datetime import UTC, datetime

import httpx
import pytest

from server.clients import linear
from server.clients import linear_feed as client
from server.clients.github_feed import FeedTokenRefused

TEAM = "6f1d3c1e-2b9a-4c47-9a2e-0d6f2f1b8a11"
SINCE = datetime(2025, 1, 2, tzinfo=UTC)
UNTIL = datetime(2025, 1, 3, 4, 5, 6, 789000, tzinfo=UTC)


@pytest.fixture
def transport(monkeypatch):
    calls = []
    replies = []
    pauses = []

    def handle(request):
        calls.append(request)
        return replies.pop(0)

    async def pause(seconds):
        pauses.append(seconds)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handle))
    monkeypatch.setattr(linear, "get_client", lambda: http)
    monkeypatch.setattr(linear, "pause", pause)
    return calls, replies, pauses, http


def page(field, nodes, cursor=None):
    info = {"hasNextPage": cursor is not None, "endCursor": cursor}
    return httpx.Response(200, json={"data": {field: {"nodes": nodes, "pageInfo": info}}})


@pytest.mark.asyncio
async def test_scan_sends_team_and_window_as_variables_with_the_raw_key(transport):
    calls, replies, pauses, http = transport
    replies.extend([page("comments", [{"id": "a"}], "c1"), page("comments", [{"id": "b"}])])
    try:
        batch = await client.pages("lin_api_secret", "comments", TEAM, SINCE, UNTIL, max_pages=3)
    finally:
        await http.aclose()
    assert batch.complete and batch.items == [{"id": "a"}, {"id": "b"}]
    assert str(calls[0].url) == "https://api.linear.app/graphql"
    assert calls[0].headers["authorization"] == "lin_api_secret"
    first, second = (json.loads(call.content) for call in calls)
    assert first["variables"] == {
        "team": TEAM,
        "since": "2025-01-02T00:00:00.000Z",
        "until": "2025-01-03T04:05:06.789Z",
        "first": linear.PAGE_SIZE,
        "after": None,
    }
    assert second["variables"]["after"] == "c1" and first["query"] == second["query"]
    assert TEAM not in first["query"] and "orderBy: updatedAt" in first["query"]
    assert pauses == [linear.PAGE_PACE_S]


@pytest.mark.asyncio
async def test_spent_budget_reports_an_incomplete_scan(transport):
    _, replies, _, http = transport
    replies.extend([page("issues", [{"n": 1}], "c1"), page("issues", [{"n": 2}], "c2")])
    try:
        batch = await client.pages("lin_api_secret", "items", TEAM, SINCE, UNTIL, max_pages=2)
    finally:
        await http.aclose()
    assert not batch.complete and batch.items == [{"n": 1}, {"n": 2}]


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor", ["c1", "", None])
async def test_repeated_or_missing_cursor_refuses_the_scan(transport, cursor):
    _, replies, _, http = transport
    info = {"hasNextPage": True, "endCursor": cursor}
    second = {"data": {"issues": {"nodes": [], "pageInfo": info}}}
    replies.extend([page("issues", [], "c1"), httpx.Response(200, json=second)])
    try:
        with pytest.raises(client.FeedProviderError, match="cursor"):
            await client.pages("lin_api_secret", "items", TEAM, SINCE, UNTIL, max_pages=5)
    finally:
        await http.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,label",
    [
        (301, "LinearError"),
        (302, "LinearError"),
        (401, "CredentialRefused"),
        (403, "LinearError"),
        (429, "RateLimited"),
        (500, "LinearError"),
    ],
)
async def test_refusal_never_quotes_the_body_or_follows_a_redirect(transport, status, label):
    calls, replies, _, http = transport
    replies.append(
        httpx.Response(
            status,
            json={"errors": [{"message": "private-canary-secret"}]},
            headers={"location": "https://evil.example"},
        )
    )
    try:
        with pytest.raises(client.FeedProviderError) as error:
            await client.team("lin_api_secret", "ENG")
    finally:
        await http.aclose()
    assert str(error.value) == f"Linear feed {label}"
    assert "private-canary" not in str(error.value) and len(calls) == 1
    # Only the refused key is the refused-credential class: a 403 or a rate limit is not.
    assert isinstance(error.value, FeedTokenRefused) is (status == 401)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "body",
    [
        {"data": {"viewer": {"id": "made-up"}}},
        {"errors": [{"message": "Entity not found: Document"}]},
        {"errors": [{"message": "made-up", "extensions": {"type": "RATELIMITED"}}]},
    ],
    ids=["data", "a not-found error", "a rate-limit error"],
)
@pytest.mark.usefixtures("draw_scope")
async def test_a_redirect_is_an_error_for_a_read_that_is_not_strict(transport, body):
    """Fails when a read that passes no `strict`, answered a redirect, takes the `data`
    of the redirect's body as its answer, or reads an error class from that body: the
    sync takes `NotFound` as the tracker saying the object is gone."""
    calls, replies, _, http = transport
    replies.append(
        httpx.Response(302, json=body, headers={"location": "https://elsewhere.example"})
    )
    try:
        with pytest.raises(linear.LinearError) as error:
            await linear.graphql(
                "lin_api_secret", "query { viewer { id } }", {}, "viewer", max_bytes=10_000
            )
    finally:
        await http.aclose()
    assert type(error.value) is linear.LinearError
    assert (error.value.reason, error.value.status) == ("http_302", 302)
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status,body",
    [
        (401, {"errors": [{"message": "private-canary-secret"}]}),
        (
            400,
            {
                "errors": [
                    {
                        "message": "private-canary-secret",
                        "extensions": {"code": "AUTHENTICATION_ERROR"},
                    }
                ]
            },
        ),
        (
            200,
            {
                "errors": [
                    {
                        "message": "private-canary-secret",
                        "extensions": {"type": "authentication error"},
                    }
                ],
                "data": None,
            },
        ),
    ],
    ids=["http-401", "code-on-a-400", "type-on-a-200"],
)
async def test_a_key_the_api_refuses_is_the_refused_credential_error(transport, status, body):
    calls, replies, _, http = transport
    replies.append(httpx.Response(status, json=body))
    try:
        with pytest.raises(FeedTokenRefused) as error:
            await client.team("lin_api_secret", "ENG")
    finally:
        await http.aclose()
    assert str(error.value) == "Linear feed CredentialRefused"
    assert "private-canary" not in str(error.value) and len(calls) == 1


@pytest.mark.asyncio
async def test_a_string_that_cannot_be_a_key_is_refused_before_any_request(transport):
    calls, _, _, http = transport
    try:
        with pytest.raises(FeedTokenRefused) as error:
            await client.team("bad key", "ENG")
    finally:
        await http.aclose()
    assert str(error.value) == "Linear feed CredentialRefused"
    assert not calls


@pytest.mark.asyncio
async def test_graphql_error_type_is_not_quoted(transport):
    _, replies, _, http = transport
    error = {"message": "x", "extensions": {"type": "private canary"}}
    replies.append(httpx.Response(200, json={"errors": [error], "data": None}))
    try:
        with pytest.raises(client.FeedProviderError) as raised:
            await client.team("lin_api_secret", "ENG")
    finally:
        await http.aclose()
    assert "canary" not in str(raised.value)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "data",
    [
        {"issues": None},
        {"issues": {"nodes": [{"n": 1}, "bad"], "pageInfo": {"hasNextPage": False}}},
        {"issues": {"nodes": [], "pageInfo": {}}},
        {"issues": {"nodes": [{}] * (linear.PAGE_SIZE + 1), "pageInfo": {"hasNextPage": False}}},
    ],
)
async def test_malformed_connection_refuses_the_whole_page(transport, data):
    _, replies, _, http = transport
    replies.append(httpx.Response(200, json={"data": data}))
    try:
        with pytest.raises(client.FeedProviderError):
            await client.pages("lin_api_secret", "items", TEAM, SINCE, UNTIL, max_pages=2)
    finally:
        await http.aclose()


@pytest.mark.asyncio
async def test_scan_size_bound_counts_every_page(transport, monkeypatch):
    _, replies, _, http = transport
    monkeypatch.setattr(client, "SCAN_MAX_BYTES", 64)
    replies.extend([page("issues", [{"t": "x" * 40}], "c1"), page("issues", [{"t": "y" * 40}])])
    try:
        with pytest.raises(client.FeedProviderError, match="size bound"):
            await client.pages("lin_api_secret", "items", TEAM, SINCE, UNTIL, max_pages=2)
    finally:
        await http.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stream,team,max_pages",
    [("review_comments", TEAM, 2), ("items", "ENG", 2), ("items", TEAM, 1), ("items", TEAM, 101)],
)
async def test_bad_scan_arguments_refuse_before_any_request(transport, stream, team, max_pages):
    calls, _, _, http = transport
    try:
        with pytest.raises(client.FeedProviderError, match="2..100 max-pages"):
            await client.pages("lin_api_secret", stream, team, SINCE, UNTIL, max_pages=max_pages)
    finally:
        await http.aclose()
    assert not calls
