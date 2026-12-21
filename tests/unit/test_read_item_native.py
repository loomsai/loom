"""The native readers map each client's answer to an item state, and each typed error to a
state or to why nothing was read; the slack reader against a Slack API in memory, the
others with their client functions replaced. No network."""

from __future__ import annotations

import time
from typing import Any

import httpx
import pytest

from server.clients import gdrive, linear, notion, slack
from server.clients.upstream_draw import DrawScope
from server.core.errors import AuthInsufficientError
from server.knowledge.app import connected_accounts, read_item, source_sync
from server.knowledge.app import read_item_native as native
from server.knowledge.app.read_item import ItemRead, ReadOptions, ReadUnavailable
from server.knowledge.domain import access_list
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from tests.unit.connected_account_fake import checked, connect
from tests.unit.slack_fake import TEAM, TOKEN, FakeSlack, refused

CHANNEL = "C0123ABCD"
PARENT = "1700000000.000100"
REPLY = "1700000300.000200"
EARLIER = "1690000000.000100"
THREAD = slack_domain.thread_address(TEAM, CHANNEL, PARENT)
PROJECT = "0f3c2b1a-1111-4222-8333-444455556666"
DOC_ID = "9a8b7c6d-1111-4222-8333-444455556666"
PAGE_ID = "1c2d3e4f-1111-4222-8333-444455556666"
FILE_ID = "file-abc_123"


def _opts(**over: Any) -> ReadOptions:
    values: dict[str, Any] = {
        "text": False,
        "deadline": time.monotonic() + 5,
        "credential": "key-acme",
    }
    values.update(over)
    return ReadOptions(**values)


def _source(kind: str, **over: Any) -> KnowledgeSource:
    items = {
        "slack": [{"type": "channel", "id": CHANNEL, "read_from": "2026-01-01T00:00:00+00:00"}],
        "linear": [{"type": "project", "id": PROJECT}],
    }.get(kind, [])
    return KnowledgeSource("acme", "team", f"{kind}-docs", kind, "src-1", items=items, **over)


@pytest.fixture
def fake(monkeypatch: pytest.MonkeyPatch, draw_scope: DrawScope) -> FakeSlack:
    fake = FakeSlack().install(monkeypatch)
    fake.channel(CHANNEL, "eng")
    return fake


# --- slack -------------------------------------------------------------------------------


async def test_a_thread_reads_its_newest_reply_from_its_parent(fake: FakeSlack) -> None:
    """The parent says the newest reply, as the sync stamps the copy: one message of one
    request, however long the thread."""
    fake.threads[(CHANNEL, PARENT)] = [
        {"ts": PARENT, "text": "question", "reply_count": 2, "latest_reply": REPLY},
        {"ts": "1700000100.000100", "text": "first answer"},
        {"ts": REPLY, "text": "answer"},
    ]
    opts = _opts(credential=TOKEN, stored={"reply_count": "2", "message_count": "3", "read_at": ""})
    got = await native.slack_thread_item(_source("slack"), THREAD, opts)
    at = slack_domain.parse_ts(REPLY)
    assert at is not None
    assert got == ItemRead(
        state="present",
        revision=source_sync.stamp_of(at),
        source_modified_at=at,
    )
    [request] = fake.requests
    assert request.url.params["limit"] == "1"


async def test_a_thread_with_no_reply_reads_its_parents_time(fake: FakeSlack) -> None:
    fake.threads[(CHANNEL, PARENT)] = [{"ts": PARENT, "text": "question"}]
    got = await native.slack_thread_item(_source("slack"), THREAD, _opts(credential=TOKEN))
    at = slack_domain.parse_ts(PARENT)
    assert at is not None
    assert got == ItemRead(
        state="present",
        revision=source_sync.stamp_of(at),
        source_modified_at=at,
    )


async def test_a_thread_outside_the_sources_channels_reads_no_access(fake: FakeSlack) -> None:
    elsewhere = slack_domain.thread_address(TEAM, "C9999ZZZZ", PARENT)
    got = await native.slack_thread_item(_source("slack"), elsewhere, _opts(credential=TOKEN))
    assert got == ItemRead(state="no_access")
    assert fake.requests == []


async def test_a_deleted_thread_reads_gone(fake: FakeSlack) -> None:
    """Not found, its parent gone from the channel's history too, and Slack still returns
    an older message of the channel: the evidence a turn removes the copy on."""
    fake.messages[CHANNEL] = [{"ts": EARLIER, "text": "before"}]
    got = await native.slack_thread_item(_source("slack"), THREAD, _opts(credential=TOKEN))
    assert got == ItemRead(state="gone", status="deleted")
    assert fake.methods() == [
        "conversations.replies",
        "conversations.history",
        "conversations.history",
    ]


async def test_a_thread_below_slacks_history_reads_unknown(fake: FakeSlack) -> None:
    """Slack stopped returning the channel's history from before a later time: no message
    older than the thread comes back, and the sync keeps the copy, so never `gone`."""
    fake.threads[(CHANNEL, PARENT)] = [{"ts": PARENT, "text": "question"}]
    fake.messages[CHANNEL] = [{"ts": EARLIER, "text": "before"}, {"ts": PARENT, "text": "q"}]
    fake.history_floor[CHANNEL] = "1710000000.000000"
    got = await native.slack_thread_item(_source("slack"), THREAD, _opts(credential=TOKEN))
    assert got == ItemRead(state="unknown")


async def test_a_thread_whose_channel_is_gone_reads_unknown(fake: FakeSlack) -> None:
    """A channel Slack no longer finds is the channel's failure, never the thread's
    deletion, as a turn takes it."""
    elsewhere = "C0999ZZZZ"
    items = [{"type": "channel", "id": elsewhere}]
    src = KnowledgeSource("acme", "team", "slack-docs", "slack", "src-1", items=items)
    address = slack_domain.thread_address(TEAM, elsewhere, PARENT)
    got = await native.slack_thread_item(src, address, _opts(credential=TOKEN))
    assert got == ItemRead(state="unknown")


async def test_a_thread_whose_parent_stays_reads_unknown(fake: FakeSlack) -> None:
    """A not-found the history does not confirm is never `gone`."""
    fake.messages[CHANNEL] = [{"ts": PARENT, "text": "question"}]
    got = await native.slack_thread_item(_source("slack"), THREAD, _opts(credential=TOKEN))
    assert got == ItemRead(state="unknown")


# When the copy was read: after the parent and its replies, before any edit below.
READ_AT = "2023-11-14T22:20:00.000Z"
EDITED_AFTER = "1700000500.000000"
EDITED_BEFORE = "1700000100.000000"


@pytest.mark.parametrize(
    ("parent", "copy", "changed"),
    [
        # The parent was deleted and the copy still holds it (two messages, one reply):
        # the sync writes the thread again without it, at the same revision.
        ({"subtype": "tombstone", "reply_count": 1}, (1, 2), True),
        # The copy was written again without the deleted parent: nothing left to write.
        ({"subtype": "tombstone", "reply_count": 1}, (1, 1), False),
        # The parent was edited after the copy was read.
        ({"reply_count": 1, "edited": {"ts": EDITED_AFTER}}, (1, 2), True),
        ({"reply_count": 1, "edited": {"ts": EDITED_BEFORE}}, (1, 2), False),
        # A middle reply was deleted: the newest reply, and so the revision, stay.
        ({"reply_count": 1}, (2, 3), True),
    ],
)
async def test_a_thread_reads_changed_on_the_syncs_own_refetch_test(
    fake: FakeSlack, parent: dict[str, Any], copy: tuple[int, int], changed: bool
) -> None:
    """At the copy's revision, a thread reads changed exactly when a turn would fetch it
    again against the copy's reply count, message count and read time."""
    fake.threads[(CHANNEL, PARENT)] = [
        {"ts": PARENT, "text": "question", "latest_reply": REPLY, **parent},
        {"ts": REPLY, "text": "answer"},
    ]
    replies, messages = copy
    # The strings the sync's own read of its copies answers.
    stored = {"reply_count": str(replies), "message_count": str(messages), "read_at": READ_AT}
    opts = _opts(credential=TOKEN, stored=stored)
    got = await native.slack_thread_item(_source("slack"), THREAD, opts)
    at = slack_domain.parse_ts(REPLY)
    assert at is not None
    assert got == ItemRead(
        state="present", revision=source_sync.stamp_of(at), source_modified_at=at, changed=changed
    )


async def test_a_throttled_thread_reads_rate_limited_with_the_wait(fake: FakeSlack) -> None:
    fake.queue("conversations.replies", httpx.Response(429, headers={"Retry-After": "30"}))
    got = await native.slack_thread_item(_source("slack"), THREAD, _opts(credential=TOKEN))
    assert got == ReadUnavailable("rate_limited", 30.0)


@pytest.mark.parametrize("error", ["invalid_auth", "not_in_channel"])
async def test_a_refused_token_reads_credential(fake: FakeSlack, error: str) -> None:
    fake.queue("conversations.replies", refused(error))
    got = await native.slack_thread_item(_source("slack"), THREAD, _opts(credential=TOKEN))
    assert got == ReadUnavailable("credential")


async def test_a_thread_past_the_answer_bound_reads_unknown(
    fake: FakeSlack, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake.threads[(CHANNEL, PARENT)] = [{"ts": PARENT, "text": "question"}]
    monkeypatch.setattr(slack, "_MAX_BODY", 8)
    got = await native.slack_thread_item(_source("slack"), THREAD, _opts(credential=TOKEN))
    assert got == ItemRead(state="unknown")


@pytest.mark.parametrize(
    "answer",
    [httpx.Response(500), refused("fatal_error"), refused("internal_error")],
)
async def test_a_failing_thread_read_reads_unavailable(
    fake: FakeSlack, answer: httpx.Response
) -> None:
    fake.queue("conversations.replies", answer)
    got = await native.slack_thread_item(_source("slack"), THREAD, _opts(credential=TOKEN))
    assert got == ReadUnavailable("unavailable")


async def test_a_thread_without_a_token_reads_credential(fake: FakeSlack) -> None:
    got = await native.slack_thread_item(_source("slack"), THREAD, _opts(credential=None))
    assert got == ReadUnavailable("credential")
    assert fake.requests == []


# --- linear ------------------------------------------------------------------------------


def _linear(
    monkeypatch: pytest.MonkeyPatch,
    state: dict[str, Any] | Exception,
    doc: dict[str, Any] | Exception | None = None,
) -> list[str]:
    calls: list[str] = []

    async def document_state(key: Any, document_id: str) -> dict[str, Any]:
        calls.append("state")
        if isinstance(state, Exception):
            raise state
        return state

    async def document(key: Any, document_id: str, *, max_bytes: int) -> dict[str, Any]:
        calls.append("document")
        if isinstance(doc, Exception):
            raise doc
        return doc or {}

    monkeypatch.setattr(linear, "document_state", document_state)
    monkeypatch.setattr(linear, "document", document)
    return calls


_LINEAR_STATE = {
    "project": {"id": PROJECT},
    "updatedAt": "2026-02-01T10:00:00.000Z",
    "url": "https://linear.example.com/acme/document/plan",
}


async def test_a_linear_document_reads_its_update_and_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _linear(monkeypatch, _LINEAR_STATE, {"content": "# Plan"})
    got = await native.linear_document_item(
        _source("linear"), _LINEAR_STATE["url"], _opts(text=True, upstream_id=DOC_ID)
    )
    assert isinstance(got, ItemRead)
    assert (got.state, got.revision, got.permalink, got.text) == (
        "present",
        "2026-02-01T10:00:00.000Z",
        _LINEAR_STATE["url"],
        "# Plan",
    )
    assert got.source_modified_at is not None
    assert calls == ["state", "document"]


@pytest.mark.parametrize(
    "over",
    [
        {},  # no text asked for: a permission recheck
        {"text": True, "stored_revision": "2026-02-01T10:00:00.000Z"},  # unchanged
    ],
)
async def test_a_linear_document_reads_no_content_it_does_not_need(
    monkeypatch: pytest.MonkeyPatch, over: dict[str, Any]
) -> None:
    calls = _linear(monkeypatch, _LINEAR_STATE, {"content": "# Plan"})
    got = await native.linear_document_item(
        _source("linear"), _LINEAR_STATE["url"], _opts(upstream_id=DOC_ID, **over)
    )
    assert isinstance(got, ItemRead)
    assert (got.state, got.revision, got.text) == ("present", "2026-02-01T10:00:00.000Z", None)
    assert calls == ["state"]


@pytest.mark.parametrize(
    "error",
    [
        linear.TooLarge("document", "too_large"),
        linear.NotFound("document", "not_found"),
        linear.LinearError("document", "forbidden", kind="forbidden"),
        linear.CredentialRefused("document", "http_401", status=401),
        linear.RateLimited("document", "rate_limited", status=429),
        linear.LinearError("document", "http_500", status=500),
    ],
)
async def test_a_linear_document_whose_text_fails_keeps_its_state(
    monkeypatch: pytest.MonkeyPatch, error: linear.LinearError
) -> None:
    """The state was read present: a failure of the text call after it drops the text,
    and never reads the document gone, refused or unavailable."""
    calls = _linear(monkeypatch, _LINEAR_STATE, error)
    got = await native.linear_document_item(
        _source("linear"), _LINEAR_STATE["url"], _opts(text=True, upstream_id=DOC_ID)
    )
    assert isinstance(got, ItemRead)
    assert (got.state, got.revision, got.permalink, got.text) == (
        "present",
        "2026-02-01T10:00:00.000Z",
        _LINEAR_STATE["url"],
        None,
    )
    assert calls == ["state", "document"]


@pytest.mark.parametrize(
    ("state", "expected"),
    [
        ({"trashed": True}, ItemRead(state="gone", status="deleted")),
        ({"archivedAt": "2026-02-01T10:00:00Z"}, ItemRead(state="gone", status="archived")),
        ({"project": {"id": "another"}}, ItemRead(state="moved")),
        (linear.NotFound("document", "not_found"), ItemRead(state="gone", status="deleted")),
        (
            linear.RateLimited("document", "rate_limited", status=429),
            ReadUnavailable("rate_limited"),
        ),
        (
            linear.CredentialRefused("document", "http_401", status=401),
            ReadUnavailable("credential"),
        ),
        (
            linear.LinearError("document", "forbidden", kind="forbidden"),
            ItemRead(state="no_access"),
        ),
        (linear.LinearError("document", "http_500", status=500), ReadUnavailable("unavailable")),
    ],
)
async def test_a_linear_document_state(
    monkeypatch: pytest.MonkeyPatch,
    state: dict[str, Any] | Exception,
    expected: ItemRead | ReadUnavailable,
) -> None:
    calls = _linear(monkeypatch, state)
    got = await native.linear_document_item(
        _source("linear"), "https://linear.example.com/acme/document/x", _opts(upstream_id=DOC_ID)
    )
    assert got == expected
    # Out of the source's projects, nothing but its state is read.
    assert calls == ["state"]


async def test_a_linear_copy_with_no_document_id_reads_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _linear(monkeypatch, {"project": {"id": PROJECT}})
    got = await native.linear_document_item(
        _source("linear"), "https://linear.example.com/acme/document/x", _opts(upstream_id="x")
    )
    assert got == ItemRead(state="unknown") and calls == []


# --- notion ------------------------------------------------------------------------------


def _notion(
    monkeypatch: pytest.MonkeyPatch,
    page: dict[str, Any] | Exception,
    blocks: Exception | None = None,
) -> list[str]:
    calls: list[str] = []

    async def read_page(token: Any, page_id: str) -> dict[str, Any]:
        calls.append("page")
        if isinstance(page, Exception):
            raise page
        return page

    async def page_blocks(token: Any, page_id: str, *, max_requests: int) -> list[dict[str, Any]]:
        calls.append("blocks")
        if blocks is not None:
            raise blocks
        return [
            {
                "type": "paragraph",
                "paragraph": {"rich_text": [{"plain_text": "Current text."}]},
            }
        ]

    monkeypatch.setattr(notion, "page", read_page)
    monkeypatch.setattr(notion, "page_blocks", page_blocks)
    return calls


_PAGE = {
    "last_edited_time": "2026-03-01T09:00:00.000Z",
    "url": "https://notion.example.com/Plan-1c2d",
    "properties": {"title": {"type": "title", "title": [{"plain_text": "Plan"}]}},
}


async def test_an_unchanged_notion_page_reads_no_blocks(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _notion(monkeypatch, _PAGE)
    got = await native.notion_page_item(
        _source("notion"),
        _PAGE["url"],
        _opts(text=True, upstream_id=PAGE_ID, stored_revision=_PAGE["last_edited_time"]),
    )
    assert isinstance(got, ItemRead)
    assert (got.state, got.revision, got.title, got.permalink, got.text) == (
        "present",
        _PAGE["last_edited_time"],
        "Plan",
        _PAGE["url"],
        None,
    )
    assert calls == ["page"]


async def test_a_changed_notion_page_reads_its_text(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _notion(monkeypatch, _PAGE)
    got = await native.notion_page_item(
        _source("notion"),
        _PAGE["url"],
        _opts(text=True, upstream_id=PAGE_ID, stored_revision="2026-01-01T00:00:00.000Z"),
    )
    assert isinstance(got, ItemRead) and got.text is not None
    assert "Current text." in got.text
    assert calls == ["page", "blocks"]


@pytest.mark.parametrize(
    "error",
    [
        notion.TooLarge("page: over the bound"),
        notion.NotFound("blocks: not found", status=404),
        notion.CredentialRefused("blocks: refused", status=403),
        notion.RateLimited("blocks: rate limited", status=429),
        notion.VendorError("blocks: failed", status=500),
    ],
)
async def test_a_notion_page_whose_blocks_fail_keeps_its_state(
    monkeypatch: pytest.MonkeyPatch, error: notion.VendorError
) -> None:
    """The state was read present: a failure of the blocks call after it drops the text,
    and never reads the page gone, refused or unavailable."""
    calls = _notion(monkeypatch, _PAGE, error)
    got = await native.notion_page_item(
        _source("notion"),
        _PAGE["url"],
        _opts(text=True, upstream_id=PAGE_ID, stored_revision="2026-01-01T00:00:00.000Z"),
    )
    assert isinstance(got, ItemRead)
    assert (got.state, got.revision, got.title, got.text) == (
        "present",
        _PAGE["last_edited_time"],
        "Plan",
        None,
    )
    assert calls == ["page", "blocks"]


@pytest.mark.parametrize(
    ("page", "expected"),
    [
        ({**_PAGE, "in_trash": True}, ItemRead(state="gone", status="deleted")),
        (notion.NotFound("page: not found", status=404), ItemRead(state="gone", status="deleted")),
        (notion.RateLimited("page: rate limited", status=429), ReadUnavailable("rate_limited")),
        (notion.CredentialRefused("page: refused", status=403), ItemRead(state="no_access")),
        (notion.CredentialRefused("page: refused", status=401), ReadUnavailable("credential")),
        (notion.VendorError("page: failed", status=500), ReadUnavailable("unavailable")),
    ],
)
async def test_a_notion_page_state(
    monkeypatch: pytest.MonkeyPatch,
    page: dict[str, Any] | Exception,
    expected: ItemRead | ReadUnavailable,
) -> None:
    _notion(monkeypatch, page)
    got = await native.notion_page_item(_source("notion"), "", _opts(upstream_id=PAGE_ID))
    assert got == expected


# --- gdrive ------------------------------------------------------------------------------


def _gdrive(
    monkeypatch: pytest.MonkeyPatch,
    meta: dict[str, Any] | Exception,
    permissions: list[dict[str, Any]] | None = None,
    export: Exception | None = None,
) -> list[str]:
    calls: list[str] = []

    async def file_meta(token: Any, file_id: str) -> dict[str, Any]:
        calls.append("meta")
        if isinstance(meta, Exception):
            raise meta
        return meta

    async def file_permissions(token: Any, file_id: str) -> list[dict[str, Any]] | None:
        calls.append("permissions")
        return permissions

    async def export_markdown(token: Any, file_id: str, *, max_bytes: int) -> str:
        calls.append("export")
        if export is not None:
            raise export
        return "Current text."

    monkeypatch.setattr(gdrive, "file_meta", file_meta)
    monkeypatch.setattr(gdrive, "file_permissions", file_permissions)
    monkeypatch.setattr(gdrive, "export_markdown", export_markdown)
    return calls


_FILE = {
    "id": FILE_ID,
    "name": "Plan",
    "mimeType": "application/vnd.google-apps.document",
    "modifiedTime": "2026-03-01T09:00:00.000Z",
    "webViewLink": "https://docs.example.com/document/d/file-abc_123/edit",
}


def _mirrored(credential_mode: str = "shared") -> KnowledgeSource:
    return _source(
        "gdrive",
        access=MIRRORED_ACCESS,
        credential_mode=credential_mode,
        owner_subject="alice@example.com" if credential_mode == "connected" else "",
    )


async def test_a_mirrored_file_reads_its_current_list(monkeypatch: pytest.MonkeyPatch) -> None:
    permissions = [{"type": "user", "role": "reader", "emailAddress": "bob@example.com"}]
    calls = _gdrive(monkeypatch, _FILE, permissions)
    got = await native.gdrive_file_item(
        _mirrored(), "", _opts(upstream_id=FILE_ID, credential=checked())
    )
    assert isinstance(got, ItemRead)
    assert (got.state, got.title, got.revision) == ("present", "Plan", _FILE["modifiedTime"])
    assert got.access == access_list.AccessList(emails=("bob@example.com",))
    assert calls == ["meta", "permissions"]


async def test_a_file_whose_list_the_store_withholds_reads_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _gdrive(monkeypatch, _FILE, None)
    got = await native.gdrive_file_item(
        _mirrored(), "", _opts(upstream_id=FILE_ID, credential=checked())
    )
    assert isinstance(got, ItemRead) and got.access == access_list.UNREAD


async def test_a_namespace_files_list_is_not_read(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _gdrive(monkeypatch, _FILE)
    got = await native.gdrive_file_item(
        _source("gdrive"),
        "",
        _opts(text=True, upstream_id=FILE_ID, credential=checked(), stored_revision="old"),
    )
    assert isinstance(got, ItemRead)
    assert (got.access, got.text) == (None, "Current text.")
    assert calls == ["meta", "export"]


@pytest.mark.parametrize(
    "error",
    [
        gdrive.TooLarge("export: over the bound"),
        gdrive.NotFound("export: not found", status=404),
        gdrive.CredentialRefused("export: refused", status=403),
        gdrive.RateLimited("export: rate limited", status=429),
        gdrive.VendorError("export: failed", status=500),
    ],
)
async def test_a_file_whose_export_fails_keeps_its_state(
    monkeypatch: pytest.MonkeyPatch, error: gdrive.VendorError
) -> None:
    """The state and the mirrored file's list were read: a failure of the export after
    them drops the text, and never reads the file gone, refused or unavailable."""
    permissions = [{"type": "user", "role": "reader", "emailAddress": "bob@example.com"}]
    calls = _gdrive(monkeypatch, _FILE, permissions, error)
    got = await native.gdrive_file_item(
        _mirrored(),
        "",
        _opts(text=True, upstream_id=FILE_ID, credential=checked(), stored_revision="old"),
    )
    assert isinstance(got, ItemRead)
    assert (got.state, got.revision, got.title, got.text) == (
        "present",
        _FILE["modifiedTime"],
        "Plan",
        None,
    )
    assert got.access == access_list.AccessList(emails=("bob@example.com",))
    assert calls == ["meta", "permissions", "export"]


@pytest.mark.parametrize(
    ("meta", "expected"),
    [
        ({**_FILE, "trashed": True}, ItemRead(state="gone", status="deleted")),
        (gdrive.NotFound("file: not found", status=404), ItemRead(state="gone", status="deleted")),
        (gdrive.RateLimited("file: rate limited", status=429), ReadUnavailable("rate_limited")),
        (gdrive.CredentialRefused("file: refused", status=403), ItemRead(state="no_access")),
        (gdrive.CredentialRefused("file: refused", status=401), ReadUnavailable("credential")),
        (gdrive.VendorError("file: failed", status=500), ReadUnavailable("unavailable")),
    ],
)
async def test_a_gdrive_file_state(
    monkeypatch: pytest.MonkeyPatch,
    meta: dict[str, Any] | Exception,
    expected: ItemRead | ReadUnavailable,
) -> None:
    _gdrive(monkeypatch, meta)
    got = await native.gdrive_file_item(
        _source("gdrive"), "", _opts(upstream_id=FILE_ID, credential=checked())
    )
    assert got == expected


async def test_a_copy_with_no_file_id_reads_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = _gdrive(monkeypatch, _FILE)
    got = await native.gdrive_file_item(
        _source("gdrive"), "", _opts(upstream_id="", credential=checked())
    )
    assert got == ItemRead(state="unknown") and calls == []


# --- a connected account -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (AuthInsufficientError("the account no longer holds"), ReadUnavailable("credential")),
        (connected_accounts.unavailable(), ReadUnavailable("credential")),
        (TimeoutError("connected checkout expired"), ReadUnavailable("deadline")),
    ],
)
@pytest.mark.parametrize(
    ("kind", "upstream_id"), [("linear", DOC_ID), ("notion", PAGE_ID), ("gdrive", FILE_ID)]
)
async def test_an_account_that_fails_during_the_text_call_fails_the_read(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    upstream_id: str,
    error: Exception,
    expected: ReadUnavailable,
) -> None:
    """The account's standing, checked again around each call, is no client error: when it
    fails during the text call, after the state read present, the read fails closed."""
    src = _source(kind, credential_mode="connected", owner_subject="alice@example.com")
    calls = {
        "linear": _linear(monkeypatch, _LINEAR_STATE, error),
        "notion": _notion(monkeypatch, _PAGE, error),
        "gdrive": _gdrive(monkeypatch, _FILE, export=error),
    }[kind]
    connect(monkeypatch, src)
    entry = read_item.reader_for(kind)
    assert entry is not None
    opts = _opts(text=True, upstream_id=upstream_id, stored_revision="old", credential=None)
    assert await read_item.read_once(src, entry, "", opts) == expected
    assert len(calls) == 2  # the state, then the text call that failed
