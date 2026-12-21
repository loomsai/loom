"""`server.clients.slack`: the token and scope rule, the fixed host, each method's draw at
its documented rate, the budget's pause after a `Retry-After`, and errors that carry the
method and Slack's code only. Every request goes through `tests.unit.slack_fake.FakeSlack`,
inside the unit suite's draw scope (`draw_scope`)."""

from __future__ import annotations

import json

import httpx
import pytest

from server.clients import slack, upstream_draw
from server.knowledge.domain import sources as domain
from tests.unit.slack_fake import OTHER_TOKEN, TOKEN, FakeSlack, refused
from tests.unit.upstream_budget_fake import FakeBudgets

CHANNEL = "C0123ABCD"
TS = "1733234567.000100"

pytestmark = pytest.mark.usefixtures("draw_scope")


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeSlack:
    return FakeSlack().install(monkeypatch)


async def test_auth_test_answers_the_scopes_on_the_fixed_host(fake: FakeSlack) -> None:
    fake.scopes = "channels:history,channels:read,users:read"
    auth = await slack.auth_test(TOKEN)
    assert auth.scopes == {"channels:history", "channels:read", "users:read"}
    assert (auth.team_id, auth.url, auth.bot_name) == (
        "T0123ABCD",
        "https://acme.slack.com/",
        "loom",
    )
    [request] = fake.requests
    assert (request.url.host, request.url.path) == ("slack.com", "/api/auth.test")
    assert request.headers["authorization"] == f"Bearer {TOKEN}"


@pytest.mark.parametrize(
    "scope",
    [
        "groups:history",
        "im:history",
        "mpim:history",
        "chat:write",
        "channels:join",
        "files:read",
        "admin",
        "foo:bar",
    ],
)
async def test_a_scope_outside_the_allowed_ones_refuses_the_token(
    fake: FakeSlack, scope: str
) -> None:
    fake.scopes = f"channels:history,channels:read,{scope}"
    with pytest.raises(slack.TokenRefused) as refused_:
        await slack.auth_test(TOKEN)
    assert (refused_.value.reason, refused_.value.scope) == ("scope_refused", scope)


@pytest.mark.parametrize(
    ("scopes", "enterprise", "reason", "scope"),
    [
        ("channels:read", False, "scope_missing", "channels:history"),
        (None, False, "scopes_unknown", ""),
        ("channels:history,channels:read", True, "org_install", ""),
    ],
)
async def test_a_token_without_its_scopes_or_installed_for_an_org_is_refused(
    fake: FakeSlack, scopes: str | None, enterprise: bool, reason: str, scope: str
) -> None:
    fake.scopes, fake.enterprise = scopes, enterprise
    with pytest.raises(slack.TokenRefused) as refused_:
        await slack.auth_test(TOKEN)
    assert (refused_.value.reason, refused_.value.scope) == (reason, scope)


def test_the_client_checks_a_channel_id_as_a_private_source_reads_it() -> None:
    # The client may not import the knowledge plane, so it keeps its own copy; the
    # domain keeps a public source to C ids.
    assert slack.CHANNEL_ID_RE.pattern == domain.PRIVATE_CHANNEL_ID_RE.pattern


@pytest.mark.parametrize("credential", [f"  {TOKEN}\n", json.dumps({"bot_token": TOKEN})])
def test_the_bot_token_is_read_bare_or_as_json(credential: str) -> None:
    assert slack.parse_credential(credential) == TOKEN


@pytest.mark.parametrize(
    ("credential", "reason"),
    [
        (json.dumps({"bot_token": "xoxp-1111111111-2222222222-abcdef"}), "not_a_bot_token"),
        ("xoxp-1111111111-2222222222-abcdef", "not_a_bot_token"),
        (json.dumps({"bot_token": TOKEN, "team": "T1"}), "not_a_bot_token"),
        (f"xoxe.{TOKEN}", "rotating_token"),
    ],
)
def test_a_credential_that_is_no_bot_token_is_refused(credential: str, reason: str) -> None:
    with pytest.raises(slack.TokenRefused) as refused_:
        slack.parse_credential(credential)
    assert refused_.value.reason == reason


async def test_a_bot_name_that_is_no_handle_is_dropped(fake: FakeSlack) -> None:
    fake.user = "<b>x"
    assert (await slack.auth_test(TOKEN)).bot_name == ""


async def test_a_429_answers_its_retry_after_and_sends_nothing_more(fake: FakeSlack) -> None:
    fake.queue("conversations.info", httpx.Response(429, headers={"Retry-After": "17"}))
    with pytest.raises(slack.Throttled) as throttled:
        await slack.channel_info(TOKEN, CHANNEL)
    assert throttled.value.retry_after_s == 17 and len(fake.requests) == 1


@pytest.mark.parametrize(
    ("error", "kind"),
    [
        ("invalid_auth", slack.TokenRefused),
        ("token_revoked", slack.TokenRefused),
        ("missing_scope", slack.MissingScope),
        ("channel_not_found", slack.ChannelNotFound),
        ("thread_not_found", slack.ThreadNotFound),
        ("not_in_channel", slack.NotInChannel),
        ("ratelimited", slack.Throttled),
        ("internal_error", slack.VendorError),
        ("something_new", slack.VendorError),
    ],
)
async def test_each_refused_answer_is_its_error_with_the_method_and_code_only(
    fake: FakeSlack, error: str, kind: type[Exception]
) -> None:
    fake.channel(CHANNEL, "design")
    fake.queue("conversations.info", refused(error, detail="a message about #secret"))
    with pytest.raises(kind) as raised:
        await slack.channel_info(TOKEN, CHANNEL)
    # A throttle is worded as every throttle is, whichever form Slack answered.
    code = "rate_limited" if error == "ratelimited" else error
    assert str(raised.value) == f"conversations.info: {code}"


@pytest.mark.parametrize("error", sorted(slack._REFUSED_TOKEN))
async def test_a_refused_token_carries_slack_s_word(fake: FakeSlack, error: str) -> None:
    """The revoked-token clock reads the word: only some of them start it."""
    fake.queue("auth.test", refused(error))
    with pytest.raises(slack.TokenRefused) as raised:
        await slack.auth_test(TOKEN)
    assert (raised.value.reason, raised.value.code) == ("refused", error)


async def test_a_token_refused_for_its_scopes_carries_no_word(fake: FakeSlack) -> None:
    fake.scopes = "channels:history,channels:read,chat:write"
    with pytest.raises(slack.TokenRefused) as raised:
        await slack.auth_test(TOKEN)
    assert (raised.value.reason, raised.value.code) == ("scope_refused", "")


async def test_a_redirect_is_refused_and_never_followed(fake: FakeSlack) -> None:
    fake.queue(
        "conversations.info", httpx.Response(302, headers={"Location": "https://example.com/"})
    )
    with pytest.raises(slack.VendorError, match="redirected"):
        await slack.channel_info(TOKEN, CHANNEL)
    assert [r.url.host for r in fake.requests] == ["slack.com"]


async def test_a_method_waits_its_tier_and_another_method_does_not(
    fake: FakeSlack, budget_waits: list[float]
) -> None:
    fake.channel(CHANNEL, "design")
    await slack.channel_info(TOKEN, CHANNEL)
    await slack.channel_info(TOKEN, CHANNEL)
    assert budget_waits == [pytest.approx(1.2)]
    await slack.auth_test(TOKEN)
    assert len(budget_waits) == 1


async def test_an_id_or_time_that_is_no_slack_value_is_refused_before_any_request(
    fake: FakeSlack,
) -> None:
    with pytest.raises(ValueError):
        await slack.channel_info(TOKEN, "D0123ABCD")
    with pytest.raises(ValueError):
        await slack.history(TOKEN, CHANNEL, oldest="x")
    with pytest.raises(ValueError):
        await slack.lookup_by_email(TOKEN, "not an email")
    assert fake.requests == []


async def test_users_info_answers_the_name_and_the_email_lower_cased(fake: FakeSlack) -> None:
    user = {
        "id": "U0123ABCD",
        "name": "ada",
        "real_name": "Ada Lovelace",
        "profile": {"display_name": "Ada", "email": "Ada@Example.COM"},
    }
    fake.queue("users.info", httpx.Response(200, json={"ok": True, "user": user}))
    found = await slack.user_info(TOKEN, "U0123ABCD")
    assert (found.name, found.email, found.is_bot) == ("Ada", "ada@example.com", False)


async def test_lookup_by_email_answers_the_member_none_or_the_missing_scope(
    fake: FakeSlack,
) -> None:
    fake.queue(
        "users.lookupByEmail", httpx.Response(200, json={"ok": True, "user": {"id": "U0123ABCD"}})
    )
    fake.queue("users.lookupByEmail", refused("users_not_found"))
    fake.queue("users.lookupByEmail", refused("missing_scope", needed="users:read.email"))
    assert await slack.lookup_by_email(TOKEN, "Ada@example.com") == "U0123ABCD"
    assert await slack.lookup_by_email(TOKEN, "bob@example.com") is None
    with pytest.raises(slack.MissingScope):
        await slack.lookup_by_email(TOKEN, "cy@example.com")
    assert fake.requests[0].url.params["email"] == "ada@example.com"


async def test_a_page_without_a_limit_asks_for_the_most_slack_hands_out(fake: FakeSlack) -> None:
    fake.channel(CHANNEL, "design")
    fake.queue("conversations.replies", httpx.Response(200, json={"ok": True, "messages": []}))
    await slack.history(TOKEN, CHANNEL, oldest=TS)
    await slack.replies(TOKEN, CHANNEL, TS)
    assert [r.url.params["limit"] for r in fake.requests] == ["999", "1000"]


async def test_the_app_s_channels_are_read_page_by_page(
    fake: FakeSlack, budget_waits: list[float]
) -> None:
    fake.page_size = 1
    fake.channel("C0000000A", "one")
    fake.channel("C0000000B", "two", archived=True)
    first, cursor = await slack.app_channels(TOKEN)
    second, end = await slack.app_channels(TOKEN, cursor=cursor)
    assert [c.name for c in first + second] == ["one", "two"] and end == ""
    assert all(c.is_member for c in first + second) and second[0].is_archived
    params = fake.requests[1].url.params
    assert (params["types"], params["exclude_archived"], params["limit"]) == (
        "public_channel",
        "false",
        "1000",
    )
    assert params["cursor"] == cursor and budget_waits == [pytest.approx(1.2)]


async def test_a_cursor_that_names_the_page_just_read_is_refused(fake: FakeSlack) -> None:
    meta = {"next_cursor": "abc"}
    fake.queue(
        "users.conversations",
        httpx.Response(200, json={"ok": True, "channels": [], "response_metadata": meta}),
    )
    with pytest.raises(slack.VendorError, match="invalid_cursor"):
        await slack.app_channels(TOKEN, cursor="abc")


async def test_a_retry_after_pauses_that_method_on_that_credential_for_every_caller(
    fake: FakeSlack, draw_scope: upstream_draw.DrawScope, upstream_budgets: FakeBudgets
) -> None:
    fake.channel(CHANNEL, "design")
    draw_scope.max_wait_s = 1.0
    fake.queue("conversations.history", httpx.Response(429, headers={"Retry-After": "30"}))
    with pytest.raises(slack.Throttled):
        await slack.history(TOKEN, CHANNEL, oldest=TS)
    upstream_budgets.advance(10)
    with pytest.raises(slack.Throttled) as held:
        await slack.history(TOKEN, CHANNEL, oldest=TS)
    assert held.value.retry_after_s == 20
    assert len(fake.requests) == 1
    fake.queue("conversations.replies", httpx.Response(200, json={"ok": True, "messages": []}))
    await slack.replies(TOKEN, CHANNEL, TS)
    # Another credential draws from its own budget.
    with upstream_draw.scope(
        "acme", "sync", credential_id="source:other", upstream="slack", principal="sync"
    ):
        await slack.history(OTHER_TOKEN, CHANNEL, oldest=TS)
    upstream_budgets.advance(20)
    await slack.history(TOKEN, CHANNEL, oldest=TS)
    assert fake.methods() == ["conversations.history"] + [
        "conversations.replies",
        "conversations.history",
        "conversations.history",
    ]
