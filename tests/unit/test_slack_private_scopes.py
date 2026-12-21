"""The token scopes of a `slack` source: a public source's token never holds a
private-channel scope, and a private source's holds those and the member email scopes,
and nothing that writes (`slack.auth_test`)."""

from __future__ import annotations

import pytest

from server.clients import slack
from tests.unit.slack_fake import PRIVATE_SCOPES, SCOPES, TOKEN, FakeSlack

pytestmark = pytest.mark.usefixtures("draw_scope")


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch) -> FakeSlack:
    return FakeSlack().install(monkeypatch)


async def test_a_public_source_s_token_holding_a_private_scope_is_refused(fake: FakeSlack) -> None:
    fake.scopes = f"{SCOPES},groups:read"
    with pytest.raises(slack.TokenRefused) as refused:
        await slack.auth_test(TOKEN)
    assert (refused.value.reason, refused.value.scope) == ("scope_refused", "groups:read")


@pytest.mark.parametrize(
    ("scopes", "reason", "scope"),
    [
        (
            "channels:history,channels:read,groups:history,groups:read,users:read",
            "scope_missing",
            "users:read.email",
        ),
        (f"{PRIVATE_SCOPES},channels:write", "scope_refused", "channels:write"),
        (f"{PRIVATE_SCOPES},im:history", "scope_refused", "im:history"),
    ],
)
async def test_a_private_source_s_token_needs_its_scopes_and_nothing_else(
    fake: FakeSlack, scopes: str, reason: str, scope: str
) -> None:
    fake.scopes = scopes
    with pytest.raises(slack.TokenRefused) as refused:
        await slack.auth_test(TOKEN, private=True)
    assert (refused.value.reason, refused.value.scope) == (reason, scope)


async def test_a_private_source_s_token_is_accepted_with_the_private_scopes(
    fake: FakeSlack,
) -> None:
    fake.scopes = PRIVATE_SCOPES
    auth = await slack.auth_test(TOKEN, private=True)
    assert {"groups:history", "groups:read", "users:read.email"} <= auth.scopes


async def test_members_are_read_page_by_page_and_no_member_id_is_dropped(
    fake: FakeSlack,
) -> None:
    fake.channel("G0123SECR", "secret", private=True)
    fake.members["G0123SECR"] = ["U0000ANN1", "U0000BEN1", "not-a-member", "U0000CAT1"]
    fake.page_size_members = 2
    found, cursor = await slack.channel_members(TOKEN, "G0123SECR")
    assert (found, cursor) == (["U0000ANN1", "U0000BEN1"], "2")
    found, cursor = await slack.channel_members(TOKEN, "G0123SECR", cursor=cursor)
    assert (found, cursor) == (["U0000CAT1"], "")
    assert fake.methods() == ["conversations.members"] * 2
    assert "conversations.members" in slack.METHOD_CLASSES
    with pytest.raises(ValueError):
        await slack.channel_members(TOKEN, "D0123ABCD")


async def test_a_member_s_confirmed_email_and_app_user_are_read(fake: FakeSlack) -> None:
    fake.users["U0000ANN1"] = {
        "id": "U0000ANN1",
        "name": "ann",
        "is_email_confirmed": True,
        "is_app_user": False,
        "profile": {"email": "Ann@Example.com"},
    }
    fake.users["U0000APP1"] = {"id": "U0000APP1", "name": "app", "is_app_user": True}
    ann = await slack.user_info(TOKEN, "U0000ANN1")
    assert (ann.email, ann.email_confirmed, ann.is_app_user) == ("ann@example.com", True, False)
    app = await slack.user_info(TOKEN, "U0000APP1")
    assert (app.email_confirmed, app.is_app_user) == (False, True)


async def test_the_workspace_directory_is_read_page_by_page_with_each_member_s_identity(
    fake: FakeSlack,
) -> None:
    fake.users["U0000ANN1"] = {
        "id": "U0000ANN1",
        "is_email_confirmed": True,
        "profile": {"email": "Ann@Example.com"},
    }
    fake.users["bad"] = {"id": "not-a-member"}
    fake.users["U0000BOT1"] = {"id": "U0000BOT1", "is_bot": True, "deleted": True}
    fake.page_size_users = 2
    found, cursor = await slack.workspace_members(TOKEN)
    assert [u.id for u in found] == ["U0000ANN1"] and cursor == "2"
    assert (found[0].email, found[0].email_confirmed) == ("ann@example.com", True)
    found, cursor = await slack.workspace_members(TOKEN, cursor=cursor)
    assert [(u.id, u.is_bot, u.deleted) for u in found] == [("U0000BOT1", True, True)]
    assert cursor == ""
    assert fake.methods() == ["users.list"] * 2
    assert "users.list" in slack.METHOD_CLASSES
