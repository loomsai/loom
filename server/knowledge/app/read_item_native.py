"""The fresh-read readers of the native kinds: a slack thread, a linear document, a notion
page and a gdrive file, each read through the client its sync reads with, registered
with `read_item` when this module is imported.

A reader maps only the client's typed errors: an upstream message never becomes a state,
a field or a log line, and no reader logs. `gone` stands only on the evidence the kind's
sync retires a copy on (`thread_removed`, `file_gone`, `_document_gone`, `_lookup`); a
not-found that evidence does not confirm reads `unknown`, as does a slack thread that may
be below the oldest history Slack returns, whose copy the sync keeps. A copy whose
upstream id is no id its client could ask about reads `unknown` too: there is no evidence
either way. The text is read after the state, in a call of its own: an error its client
answers there, a text past the size bound included, drops the text and keeps the state
read. A connected account whose standing fails during that call, or whose checkout
expires, is no client error: it leaves the reader, and `read_item.read_once` fails the
read as `credential` or `deadline`.
"""

from __future__ import annotations

import contextlib
from typing import Any

from server.clients import gdrive, linear, notion, slack
from server.clients._checked_access import CheckedAccess
from server.core.datetimes import parse_iso_aware
from server.knowledge.app import read_item, source_sync_notion, source_sync_slack
from server.knowledge.app import source_sync as sync
from server.knowledge.app.read_item import ItemRead, ReadOptions, ReadUnavailable
from server.knowledge.domain import access_list, convert
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.sources import (
    GDRIVE_MIME_TYPES,
    KnowledgeSource,
    item_ids,
    mirror_synced,
)
from server.settings import settings

_GONE = ItemRead(state="gone", status="deleted")
_UNKNOWN = ItemRead(state="unknown")
_NO_ACCESS = ItemRead(state="no_access")
_CREDENTIAL = ReadUnavailable("credential")
_RATE_LIMITED = ReadUnavailable("rate_limited")
_UNAVAILABLE = ReadUnavailable("unavailable")


def _value(value: Any) -> str | None:
    """An upstream field as text; None for none."""
    return str(value or "") or None


def slack_thread(address: str) -> bool:
    """A thread's address; a channel-day has none of its own to re-read."""
    parsed = slack_domain.parse_address(address)
    return parsed is not None and bool(parsed.thread_ts)


async def slack_thread_item(
    src: KnowledgeSource, address: str, opts: ReadOptions
) -> ItemRead | ReadUnavailable:
    """A thread's newest reply time, stamped as its sync stamps the copy's revision, from
    its parent: one request, however long the thread. It reads changed whenever a turn
    would fetch it again against the copy's stored counts and read time
    (`thread_behind`), as for a parent edited or deleted since, whose replies the sync
    keeps; it is `gone` only on the evidence a turn removes its copy on
    (`thread_removed`). A thread outside the source's channels is read nothing of."""
    parsed = slack_domain.parse_address(address)
    if parsed is None or not parsed.thread_ts:
        return _UNKNOWN
    cid, ts = parsed.channel_id, parsed.thread_ts
    if cid not in {str(item.get("id") or "") for item in src.items}:
        return _NO_ACCESS
    if not isinstance(opts.credential, str):
        return _CREDENTIAL
    try:
        token = slack.parse_credential(opts.credential)
        try:
            page = await slack.replies(token, cid, ts, limit=1)
        except (slack.ThreadNotFound, slack.ChannelNotFound):
            return _GONE if await source_sync_slack.thread_removed(token, cid, ts) else _UNKNOWN
    except slack.Throttled as e:
        return ReadUnavailable("rate_limited", float(e.retry_after_s))
    except (slack.CredentialRefused, slack.NotInChannel):
        return _CREDENTIAL
    except slack.TooLarge:
        return _UNKNOWN
    except slack.VendorError:
        return _UNAVAILABLE
    if not page.messages:
        return _UNKNOWN
    parent = page.messages[0]
    at = slack_domain.parse_ts(
        max(ts, str(parent.get("latest_reply") or ts), key=slack_domain.ts_key)
    )
    return ItemRead(
        state="present",
        revision=sync.stamp_of(at) if at is not None else None,
        source_modified_at=at,
        changed=bool(source_sync_slack.thread_behind(parent, opts.stored)),
    )


def linear_document(address: str) -> bool:
    return "/document/" in address


async def linear_document_item(
    src: KnowledgeSource, address: str, opts: ReadOptions
) -> ItemRead | ReadUnavailable:
    """A document's state and, while it is in one of the source's projects, its last
    update and link; its text only when asked and its revision differs from the copy's,
    so an unchanged document costs one request. A document moved to another project
    reads `moved`, and its sync judges its retirement."""
    document_id, key = opts.upstream_id, opts.credential
    if not linear.valid_id(document_id):
        return _UNKNOWN
    if not key:
        return _CREDENTIAL
    try:
        state = await linear.document_state(key, document_id)
    except linear.NotFound:
        return _GONE
    except linear.RateLimited:
        return _RATE_LIMITED
    except linear.CredentialRefused:
        return _CREDENTIAL
    except linear.LinearError as e:
        return _NO_ACCESS if e.refused else _UNAVAILABLE
    if state.get("trashed"):
        return _GONE
    if state.get("archivedAt"):
        return ItemRead(state="gone", status="archived")
    project = state.get("project")
    if not isinstance(project, dict) or project.get("id") not in item_ids(src.items, "project"):
        return ItemRead(state="moved")
    revision = _value(state.get("updatedAt"))
    text = None
    if opts.text and revision != opts.stored_revision:
        with contextlib.suppress(linear.LinearError):
            doc = await linear.document(
                key, document_id, max_bytes=settings.knowledge_source_sync_max_file_bytes
            )
            text = str(doc.get("content") or "")
    return ItemRead(
        state="present",
        revision=revision,
        source_modified_at=parse_iso_aware(revision),
        permalink=_value(state.get("url")),
        text=text,
    )


async def notion_page_item(
    src: KnowledgeSource, address: str, opts: ReadOptions
) -> ItemRead | ReadUnavailable:
    """A page's last edit, title and link; its text only when asked and its revision
    differs from the copy's, so an unchanged page costs one request."""
    page_id, token = opts.upstream_id, opts.credential
    if not notion.valid_id(page_id):
        return _UNKNOWN
    if not token:
        return _CREDENTIAL
    try:
        page = await notion.page(token, page_id)
    except notion.NotFound:
        return _GONE
    except notion.RateLimited:
        return _RATE_LIMITED
    except notion.CredentialRefused as e:
        return _NO_ACCESS if e.status == 403 else _CREDENTIAL
    except notion.VendorError:
        return _UNAVAILABLE
    if page.get("in_trash"):
        return _GONE
    revision = _value(page.get("last_edited_time"))
    text = None
    if opts.text and revision != opts.stored_revision:
        with contextlib.suppress(notion.VendorError):
            blocks = await notion.page_blocks(
                token, page_id, max_requests=source_sync_notion.MAX_BLOCK_REQUESTS
            )
            text = convert.page_markdown(blocks)[0]
    return ItemRead(
        state="present",
        revision=revision,
        source_modified_at=parse_iso_aware(revision),
        title=notion.title_of(page) or None,
        permalink=_value(page.get("url")),
        text=text,
    )


async def gdrive_file_item(
    src: KnowledgeSource, address: str, opts: ReadOptions
) -> ItemRead | ReadUnavailable:
    """A file's last change, name and link, and for a source whose copies sit in a mirror
    its current permission list (`unread` when the store will not say). A native
    document's text only when asked and its revision differs from the copy's."""
    file_id, credential = opts.upstream_id, opts.credential
    if not gdrive.valid_file_id(file_id):
        return _UNKNOWN
    if not credential:
        return _CREDENTIAL
    try:
        token = (
            credential
            if isinstance(credential, CheckedAccess)
            else await gdrive.access_token(gdrive.parse_service_account(credential))
        )
        meta = await gdrive.file_meta(token, file_id)
        if meta.get("trashed"):
            return _GONE
        access = None
        if mirror_synced(src):
            permissions = await gdrive.file_permissions(token, file_id)
            access = access_list.from_drive_permissions(permissions)
    except gdrive.NotFound:
        return _GONE
    except gdrive.RateLimited:
        return _RATE_LIMITED
    except gdrive.CredentialRefused as e:
        # A 403 is this file refused to the account; a 401, or a key the token endpoint
        # refuses, is the credential itself.
        return _NO_ACCESS if e.status == 403 else _CREDENTIAL
    except gdrive.VendorError:
        return _UNAVAILABLE
    revision = _value(meta.get("modifiedTime"))
    text = None
    if (
        opts.text
        and revision != opts.stored_revision
        and meta.get("mimeType") == GDRIVE_MIME_TYPES["docs"]
    ):
        with contextlib.suppress(gdrive.VendorError):
            text = await gdrive.export_markdown(
                token, file_id, max_bytes=settings.knowledge_source_sync_max_file_bytes
            )
    return ItemRead(
        state="present",
        revision=revision,
        source_modified_at=parse_iso_aware(revision),
        title=_value(meta.get("name")),
        permalink=sync.source_uri_of(meta) or None,
        text=text,
        access=access,
    )


read_item.register(
    "slack", slack_thread_item, binds=slack_thread, stored=source_sync_slack.stored_of
)
read_item.register("linear", linear_document_item, binds=linear_document)
read_item.register("notion", notion_page_item)
read_item.register("gdrive", gdrive_file_item)
