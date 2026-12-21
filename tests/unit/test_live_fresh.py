"""A fresh read re-reads one cited copy through its source's own credential, in one live
leg: it answers the item's current state and whether it changed, never writes the copy,
and asks the source's sync to run when the item is gone, moved or changed. A mirrored
item the caller may no longer read answers `no_access` with nothing else, and a copy one
of the source's exclusion rules removes answers `excluded` with no upstream call."""

from __future__ import annotations

import contextlib
import time
from collections.abc import AsyncIterator, Iterator, Sequence
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from typing import Any

import httpx
import pytest

from server.auth import context
from server.auth.jwt import AuthInfo
from server.auth.reader_identity import ReaderIdentity
from server.clients import gdrive, upstream_draw
from server.clients._checked_access import CheckedAccess
from server.core import background, ch, request_work
from server.core.errors import AuthInsufficientError
from server.core.fresh import Fresh, FreshItem, FreshUnavailable
from server.core.hashing import sha256_text
from server.knowledge.app import (
    connected_accounts,
    mirrors,
    read_item,
    source_access,
    source_draw,
    source_push,
    source_sync,
    sources,
)
from server.knowledge.app.read_item import ItemRead, ReaderEntry, ReadOptions, ReadUnavailable
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.source_rules import parse_rule
from server.knowledge.domain.sources import MIRRORED_ACCESS, KnowledgeSource
from server.knowledge.store import discussion_turns
from server.knowledge.store import source_access as access_store
from server.knowledge.store import source_controls as controls_store
from server.knowledge.store import source_governance as gov_store
from server.knowledge.store import source_rules as rules_store
from server.knowledge.store import sources as source_store
from server.knowledge.store.source_governance import StoredItem
from server.live.app import broker, fresh
from server.observability import metrics
from server.operations.base import Role
from server.settings import settings
from tests.fixtures.live.registrations import reach
from tests.unit.connected_account_fake import connect
from tests.unit.slack_fake import TEAM, TOKEN, FakeSlack
from tests.unit.upstream_budget_fake import FakeBudgets

KIND = "fixture_issue"
SOURCE_ID = "5b0a3a0e-6f43-4b8e-9f43-1d2c3b4a5f60"
EARLIER_SOURCE_ID = "7d6c5b4a-0000-4000-8000-000000000000"
MIRROR = "acl-0123456789abcdef01234567"
CHANNEL = "C0123ABCD"
PARENT = "1700000000.000100"
FILE_ID = "file-abc_123"
URI = "https://issues.example.com/ISSUE-7"


class _Statements:
    """A ClickHouse client that refuses and records every statement: a fresh read sends
    none of its own, its audit row and its rules read (`rule_rows`) aside."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    def __getattr__(self, name: str) -> Any:
        async def refuse(*args: Any, **kwargs: Any) -> Any:
            self.sent.append(name)
            raise AssertionError(f"a fresh read sent a statement: {name}")

        return refuse


@pytest.fixture(autouse=True)
def statements(monkeypatch: pytest.MonkeyPatch) -> _Statements:
    client = _Statements()
    monkeypatch.setattr(ch, "_ch", client)
    return client


@pytest.fixture(autouse=True)
def rule_rows(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The active exclusion rule rows the rules read answers: none unless a test adds
    one."""
    held: list[dict[str, Any]] = []

    async def read_active(
        org: str, namespace: str, names: Sequence[str], **kwargs: Any
    ) -> list[dict[str, Any]]:
        return [dict(row) for row in held]

    monkeypatch.setattr(rules_store, "read_active", read_active)
    return held


def _rule_row(kind: str, value: dict[str, str], *, source_kind: str) -> dict[str, Any]:
    """An active rule row of the registry's source, its keys as set_rules writes them."""
    _, stored, keys = parse_rule(source_kind, kind, value, "")
    return {
        "source_id": SOURCE_ID,
        "rule_id": "r_1",
        "version": 1,
        "kind": kind,
        "value": stored,
        "match_keys": list(keys),
        "note": "",
        "created_by": "human:ana@example.com",
        "created_at": datetime(2026, 12, 1, tzinfo=UTC),
    }


@pytest.fixture(autouse=True)
def _no_sync_asked() -> Iterator[None]:
    fresh._SYNC_ASKED.clear()
    yield
    fresh._SYNC_ASKED.clear()


@pytest.fixture
def rows(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """Every audit row the broker writes, with its event and scope."""
    written: list[dict[str, Any]] = []

    async def emit(
        event: str,
        org: str,
        namespace: str,
        actor: str,
        subjects: list[dict[str, Any]],
        request_id: str = "",
    ) -> None:
        written.extend(
            {"event": event, "org": org, "namespace": namespace, "subject": s} for s in subjects
        )

    monkeypatch.setattr(broker, "_emit", emit)
    return written


class _Upstream:
    """The fixture kind's upstream: each read draws one call from the leg's budget, as a
    client does, then answers the next scripted step, the last one repeating."""

    def __init__(self) -> None:
        self.steps: list[ItemRead | ReadUnavailable | BaseException] = [ItemRead("present")]
        self.calls = 0
        self.opts: list[ReadOptions] = []
        self.scopes: list[upstream_draw.DrawScope] = []

    def script(self, *steps: ItemRead | ReadUnavailable | BaseException) -> None:
        self.steps = list(steps)

    async def __call__(
        self, src: KnowledgeSource, address: str, opts: ReadOptions
    ) -> ItemRead | ReadUnavailable:
        scope = upstream_draw.current()
        assert scope is not None
        self.scopes.append(scope)
        await upstream_draw.draw()
        self.calls += 1
        self.opts.append(opts)
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        if isinstance(step, BaseException):
            raise step
        return step


@pytest.fixture
def upstream(monkeypatch: pytest.MonkeyPatch) -> _Upstream:
    one = _Upstream()
    monkeypatch.setitem(read_item.READERS, KIND, ReaderEntry(one, lambda address: True))
    return one


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> dict[str, KnowledgeSource]:
    """The active sources by name, as the read and its sync request read them, and the
    shared credential every one opens."""
    held: dict[str, KnowledgeSource] = {}

    async def source(org: str, namespace: str, name: str) -> KnowledgeSource | None:
        found = held.get(name)
        return found if found is not None and found.namespace == namespace else None

    monkeypatch.setattr(source_store, "get_source", source)
    monkeypatch.setattr(sources, "credential_of", lambda src, warn=True: TOKEN)
    return held


@pytest.fixture
def asked(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, bool]]:
    """Each sync request a fresh read makes: the source and whether it was a delivery."""
    made: list[tuple[str, bool]] = []

    @contextlib.asynccontextmanager
    async def lease(org: str, namespace: str) -> AsyncIterator[None]:
        yield

    async def request_sync(src: KnowledgeSource, *, delivered: bool = True) -> None:
        made.append((src.name, delivered))

    monkeypatch.setattr(sources, "sources_lease", lease)
    monkeypatch.setattr(source_push, "request_sync", request_sync)
    return made


def _source(name: str = "issues", *, kind: str = KIND, **over: Any) -> KnowledgeSource:
    return KnowledgeSource("acme", "team", name, kind, SOURCE_ID, version=3, **over)


def _item(**over: Any) -> FreshItem:
    values: dict[str, Any] = {
        "org": "acme",
        "namespace": "team",
        "source_name": "issues",
        "kind": KIND,
        "upstream_id": "ISSUE-7",
        "stored_revision": "r1",
        "stored_sha256": sha256_text("old text"),
        "mirrored": False,
        "range": None,
        "source_uri": URI,
    }
    values.update(over)
    return FreshItem(**values)


async def _verify(item: FreshItem, **reach_over: Any) -> Fresh | FreshUnavailable:
    result = await fresh.verify(item, reach(**reach_over), deadline=time.monotonic() + 5)
    assert await background.drain_task_sets(timeout_s=5)
    return result


# --- the item's state --------------------------------------------------------------------


async def test_an_item_closed_upstream_reads_closed_and_changed(
    upstream: _Upstream,
    registry: dict[str, KnowledgeSource],
    asked: list[tuple[str, bool]],
    rows: list[dict[str, Any]],
    statements: _Statements,
) -> None:
    registry["issues"] = _source()
    upstream.script(ItemRead("present", revision="r2", status="closed", title="Login fails"))
    got = await _verify(_item())
    assert isinstance(got, Fresh)
    assert (got.state, got.status, got.changed, got.title) == (
        "present",
        "closed",
        True,
        "Login fails",
    )
    assert got.read_at is not None and got.text is None
    # The copy is never written; the leg's audit row is the one record.
    assert statements.sent == []
    [row] = rows
    assert row["event"] == "live.leg" and (row["org"], row["namespace"]) == ("acme", "team")
    subject = row["subject"]
    assert (subject["operation_id"], subject["state"]) == (KIND, "searched")
    assert subject["locators"] == [URI]
    assert asked == [("issues", False)]


@pytest.mark.parametrize(
    ("failure", "state"),
    [
        (ReadUnavailable("rate_limited", 5.0), "rate_limited"),
        (ReadUnavailable("unavailable"), "unavailable"),  # after the one retry
        (ReadUnavailable("credential"), "unavailable"),
        (ReadUnavailable("deadline"), "cut_off"),
    ],
)
async def test_a_read_that_failed_still_names_its_item(
    upstream: _Upstream,
    registry: dict[str, KnowledgeSource],
    rows: list[dict[str, Any]],
    failure: ReadUnavailable,
    state: str,
) -> None:
    """The leg's row is a fresh read's one record, so it names the item it asked about
    whether or not the upstream answered."""
    registry["issues"] = _source()
    upstream.script(failure)
    assert isinstance(await _verify(_item()), FreshUnavailable)
    [row] = rows
    assert (row["subject"]["state"], row["subject"]["locators"]) == (state, [URI])


async def test_an_unchanged_item_asks_no_sync(
    upstream: _Upstream, registry: dict[str, KnowledgeSource], asked: list[tuple[str, bool]]
) -> None:
    registry["issues"] = _source()
    upstream.script(ItemRead("present", revision="r1", status="open"))
    got = await _verify(_item(range=(0, 4)))
    assert isinstance(got, Fresh) and (got.changed, got.text) == (False, None)
    assert asked == []


async def test_an_item_its_reader_finds_changed_at_the_same_revision_reads_changed(
    upstream: _Upstream, registry: dict[str, KnowledgeSource], asked: list[tuple[str, bool]]
) -> None:
    """A change its revision does not show, as a slack thread whose parent was deleted,
    reads changed and asks the sync."""
    registry["issues"] = _source()
    upstream.script(ItemRead("present", revision="r1", changed=True))
    got = await _verify(_item())
    assert isinstance(got, Fresh) and (got.state, got.changed) == ("present", True)
    assert asked == [("issues", False)]


async def test_a_changed_item_serves_the_live_text_over_the_range(
    upstream: _Upstream, registry: dict[str, KnowledgeSource], asked: list[tuple[str, bool]]
) -> None:
    """With no revision to compare, the text's hash says whether the item changed."""
    registry["issues"] = _source()
    upstream.script(ItemRead("present", text="new text here"))
    got = await _verify(_item(stored_revision="", range=(0, 8)))
    assert isinstance(got, Fresh) and (got.changed, got.text) == (True, "new text")
    assert upstream.opts[0].text is True and upstream.opts[0].stored_revision == ""
    upstream.script(ItemRead("present", text="old text"))
    fresh._SYNC_ASKED.clear()
    got = await _verify(_item(stored_revision="", range=(0, 3)))
    assert isinstance(got, Fresh) and (got.changed, got.text) == (False, None)


async def test_a_long_upstream_value_is_cut_to_its_bound(
    upstream: _Upstream, registry: dict[str, KnowledgeSource], asked: list[tuple[str, bool]]
) -> None:
    registry["issues"] = _source()
    upstream.script(ItemRead("present", revision="r1", title="t" * 5000, status="s" * 100))
    got = await _verify(_item())
    assert isinstance(got, Fresh)
    assert (len(got.title or ""), len(got.status or "")) == (1024, 64)


async def test_an_item_the_upstream_does_not_say_reads_unavailable(
    upstream: _Upstream, registry: dict[str, KnowledgeSource], asked: list[tuple[str, bool]]
) -> None:
    registry["issues"] = _source()
    upstream.script(ItemRead("unknown"))
    assert await _verify(_item()) == FreshUnavailable(reason="unavailable")
    assert asked == []


async def test_a_notion_page_in_the_trash_reads_gone(
    monkeypatch: pytest.MonkeyPatch,
    registry: dict[str, KnowledgeSource],
    asked: list[tuple[str, bool]],
) -> None:
    from server.clients import notion

    async def page(token: Any, page_id: str) -> dict[str, Any]:
        await upstream_draw.draw()
        return {"in_trash": True, "last_edited_time": "2026-03-01T09:00:00.000Z"}

    monkeypatch.setattr(notion, "page", page)
    registry["pages"] = _source("pages", kind="notion")
    item = _item(
        source_name="pages",
        kind="notion",
        upstream_id="1c2d3e4f-1111-4222-8333-444455556666",
        source_uri="https://notion.example.com/Plan-1c2d",
    )
    got = await _verify(item)
    assert isinstance(got, Fresh)
    assert (got.state, got.status, got.changed) == ("gone", "deleted", True)
    assert asked == [("pages", False)]


async def test_each_read_is_counted_by_kind_and_outcome(
    monkeypatch: pytest.MonkeyPatch,
    upstream: _Upstream,
    registry: dict[str, KnowledgeSource],
    asked: list[tuple[str, bool]],
) -> None:
    counted: list[tuple[str, str]] = []
    monkeypatch.setattr(
        metrics, "record_live_verify", lambda *, kind, outcome: counted.append((kind, outcome))
    )
    registry["issues"] = _source()
    upstream.script(ItemRead("gone", status="deleted"), ReadUnavailable("rate_limited"))
    await _verify(_item())
    await _verify(_item())
    await _verify(_item(source_name="missing"))
    # A kind with no reader is `other`: the attribute stays a closed set.
    await _verify(_item(kind="fixture_unknown"))
    assert counted == [
        (KIND, "gone"),
        (KIND, "rate_limited"),
        (KIND, "no_binding"),
        ("other", "no_binding"),
    ]


async def test_a_verify_leg_is_counted_under_its_source_kind(
    monkeypatch: pytest.MonkeyPatch, upstream: _Upstream, registry: dict[str, KnowledgeSource]
) -> None:
    kinds: list[str] = []

    def record_live_leg(*, kind: str, state: str, reason: str, seconds: float) -> None:
        kinds.append(kind)

    monkeypatch.setattr(metrics, "record_live_leg", record_live_leg)
    registry["issues"] = _source()
    await _verify(_item())
    assert kinds == [KIND]


async def test_a_verify_legs_breaker_is_counted_under_its_source_kind(
    monkeypatch: pytest.MonkeyPatch, upstream: _Upstream, registry: dict[str, KnowledgeSource]
) -> None:
    """Its transitions count under the kind its legs count under, so the alerts on legs and
    on breakers name one kind."""
    moved: list[tuple[str, str]] = []

    def record_live_breaker_transition(*, kind: str, state: str) -> None:
        moved.append((kind, state))

    monkeypatch.setattr(metrics, "record_live_breaker_transition", record_live_breaker_transition)
    registry["issues"] = _source()
    upstream.script(ReadUnavailable("unavailable"))
    for _ in range(settings.live_breaker_failures):
        assert await _verify(_item()) == FreshUnavailable(reason="unavailable")
    assert moved == [(KIND, "open")]


# --- a deleted slack thread asks its sync once a minute ----------------------------------


async def test_a_deleted_thread_reads_gone_and_asks_its_sync_once(
    monkeypatch: pytest.MonkeyPatch,
    registry: dict[str, KnowledgeSource],
    asked: list[tuple[str, bool]],
    statements: _Statements,
) -> None:
    slack = FakeSlack().install(monkeypatch)
    slack.channel(CHANNEL, "eng")
    # Slack still returns an older message of the channel: the thread's absence is
    # evidence, not the end of the history Slack returns.
    slack.messages[CHANNEL] = [{"ts": "1690000000.000100", "text": "before"}]
    registry["chat"] = _source(
        "chat", kind="slack", items=[{"type": "channel", "id": CHANNEL, "read_from": ""}]
    )
    item = _item(
        source_name="chat",
        kind="slack",
        upstream_id=f"{CHANNEL}/{PARENT}",
        source_uri=slack_domain.thread_address(TEAM, CHANNEL, PARENT),
    )
    got = await _verify(item)
    assert isinstance(got, Fresh) and (got.state, got.status, got.changed) == (
        "gone",
        "deleted",
        True,
    )
    assert asked == [("chat", False)]
    # Within the spacing a second read finds it gone again and asks nothing.
    again = await _verify(item)
    assert isinstance(again, Fresh) and again.state == "gone"
    assert asked == [("chat", False)]
    assert statements.sent == []


async def test_a_thread_asks_its_sync_only_when_the_sync_would_fetch_it_again(
    monkeypatch: pytest.MonkeyPatch,
    registry: dict[str, KnowledgeSource],
    asked: list[tuple[str, bool]],
) -> None:
    """At the copy's revision, a thread whose deleted parent the copy already dropped
    (its message count is the live reply count) reads unchanged and asks nothing; a copy
    that still holds the parent reads changed and asks its sync."""
    reply = "1700000300.000200"
    slack = FakeSlack().install(monkeypatch)
    slack.channel(CHANNEL, "eng")
    slack.threads[(CHANNEL, PARENT)] = [
        {"ts": PARENT, "subtype": "tombstone", "reply_count": 1, "latest_reply": reply},
        {"ts": reply, "text": "answer"},
    ]
    registry["chat"] = _source(
        "chat", kind="slack", items=[{"type": "channel", "id": CHANNEL, "read_from": ""}]
    )
    at = slack_domain.parse_ts(reply)
    assert at is not None
    rewritten = _item(
        source_name="chat",
        kind="slack",
        upstream_id=f"{CHANNEL}/{PARENT}",
        source_uri=slack_domain.thread_address(TEAM, CHANNEL, PARENT),
        stored_revision=source_sync.stamp_of(at),
        stored={
            "read_at": source_sync.stamp_of(at + timedelta(minutes=1)),
            "reply_count": "1",
            "message_count": "1",
        },
    )
    got = await _verify(rewritten)
    assert isinstance(got, Fresh) and (got.state, got.changed) == ("present", False)
    assert asked == []
    got = await _verify(replace(rewritten, stored={**rewritten.stored, "message_count": "2"}))
    assert isinstance(got, Fresh) and (got.state, got.changed) == ("present", True)
    assert asked == [("chat", False)]


async def test_a_sync_request_skips_a_source_recreated_meanwhile(
    upstream: _Upstream, registry: dict[str, KnowledgeSource], asked: list[tuple[str, bool]]
) -> None:
    src = registry["issues"] = _source()
    upstream.script(ItemRead("gone", status="deleted"))
    got = await fresh.verify(_item(), reach(), deadline=time.monotonic() + 5)
    # Re-created under the same name before the request runs: the request is not its.
    registry["issues"] = replace(src, source_id=EARLIER_SOURCE_ID)
    assert await background.drain_task_sets(timeout_s=5)
    assert isinstance(got, Fresh) and got.state == "gone"
    assert asked == []


async def test_a_failed_sync_request_never_fails_the_read(
    monkeypatch: pytest.MonkeyPatch,
    upstream: _Upstream,
    registry: dict[str, KnowledgeSource],
    asked: list[tuple[str, bool]],
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def down(src: KnowledgeSource, *, delivered: bool = True) -> None:
        raise ConnectionError("store detail that must not be logged")

    monkeypatch.setattr(source_push, "request_sync", down)
    registry["issues"] = _source()
    upstream.script(ItemRead("moved"))
    got = await _verify(_item())
    assert isinstance(got, Fresh) and (got.state, got.changed) == ("moved", True)
    assert "ConnectionError" in caplog.text and "store detail" not in caplog.text


# --- exclusion rules ---------------------------------------------------------------------


def _thread_copy(monkeypatch: pytest.MonkeyPatch, uri: str) -> list[tuple[str, str]]:
    """The chat source's stored copy of the thread at `uri`, with no turn map, as the
    rules judge it; the (namespace, tag) of each copies read."""
    reads: list[tuple[str, str]] = []
    copy = StoredItem(
        uri,
        "#eng thread",
        2,
        {
            "source_channel_id": CHANNEL,
            "source_thread_ts": PARENT,
            "source_item_type": "slack_thread",
            "ingested_from": f"{CHANNEL}/{PARENT}",
        },
        "",
        False,
    )

    async def stored_copies(
        org: str, namespace: str, tag: str, uris: Sequence[str], **kwargs: Any
    ) -> dict[str, StoredItem]:
        reads.append((namespace, tag))
        return {u: copy for u in uris if u == uri}

    async def turn_maps_many(org: str, keys: Sequence[Any], **kwargs: Any) -> dict[Any, Any]:
        return {}

    monkeypatch.setattr(gov_store, "stored_copies", stored_copies)
    monkeypatch.setattr(discussion_turns, "turn_maps_many", turn_maps_many)
    return reads


async def test_a_copy_an_exclusion_rule_removes_reads_excluded_and_reads_nothing(
    monkeypatch: pytest.MonkeyPatch,
    registry: dict[str, KnowledgeSource],
    rule_rows: list[dict[str, Any]],
    asked: list[tuple[str, bool]],
    rows: list[dict[str, Any]],
) -> None:
    """A copy an active rule removes is not read upstream: the copy is judged as stored,
    a container rule on its channel, and no upstream call is made."""
    slack = FakeSlack().install(monkeypatch)
    slack.channel(CHANNEL, "eng")
    slack.threads[(CHANNEL, PARENT)] = [{"ts": PARENT, "text": "question"}]
    registry["chat"] = _source(
        "chat", kind="slack", items=[{"type": "channel", "id": CHANNEL, "read_from": ""}]
    )
    uri = slack_domain.thread_address(TEAM, CHANNEL, PARENT)
    reads = _thread_copy(monkeypatch, uri)
    item = _item(
        source_name="chat", kind="slack", upstream_id=f"{CHANNEL}/{PARENT}", source_uri=uri
    )
    # A rule on another channel leaves the copy, and the thread is read.
    rule_rows.append(_rule_row("container", {"container_id": "C0999ZZZZ"}, source_kind="slack"))
    got = await _verify(item)
    assert isinstance(got, Fresh) and got.state == "present"
    assert slack.methods() == ["conversations.replies"]
    rule_rows[:] = [_rule_row("container", {"container_id": CHANNEL}, source_kind="slack")]
    assert await _verify(item) == FreshUnavailable(reason="excluded")
    assert slack.methods() == ["conversations.replies"]
    assert reads == [("team", "source:chat")] * 2
    # One leg, the first read's: an excluded read runs none, and asks no sync.
    assert len(rows) == 1 and asked == [("chat", False)]


async def test_rules_that_cannot_be_read_refuse_the_read(
    upstream: _Upstream,
    registry: dict[str, KnowledgeSource],
    rule_rows: list[dict[str, Any]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A rule this build does not read, or a rules read that fails, refuses the read as
    it blocks a sync turn: never taken for no rule."""
    registry["issues"] = _source()
    unread = _rule_row("document", {"address": URI}, source_kind="linear")
    rule_rows.append({**unread, "kind": "future_kind"})
    assert await _verify(_item()) == FreshUnavailable(reason="unavailable")

    async def down(*args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        raise ConnectionError("store down")

    monkeypatch.setattr(rules_store, "read_active", down)
    assert await _verify(_item()) == FreshUnavailable(reason="unavailable")
    assert upstream.calls == 0


async def test_a_rule_whose_change_is_pending_keeps_the_copy_from_the_read(
    monkeypatch: pytest.MonkeyPatch,
    registry: dict[str, KnowledgeSource],
    rule_rows: list[dict[str, Any]],
    asked: list[tuple[str, bool]],
) -> None:
    """A fresh read applies a rule from its save, as the sync gate does, though governance
    waits for the rule's change to apply before it removes the copy."""
    slack = FakeSlack().install(monkeypatch)
    slack.channel(CHANNEL, "eng")
    slack.threads[(CHANNEL, PARENT)] = [{"ts": PARENT, "text": "question"}]
    registry["chat"] = _source(
        "chat", kind="slack", items=[{"type": "channel", "id": CHANNEL, "read_from": ""}]
    )
    uri = slack_domain.thread_address(TEAM, CHANNEL, PARENT)
    _thread_copy(monkeypatch, uri)
    rule_rows.append(_rule_row("container", {"container_id": CHANNEL}, source_kind="slack"))

    async def read_changes(
        org: str, namespace: str, names: Sequence[str], **kwargs: Any
    ) -> list[dict[str, Any]]:
        # The rule's change waits on its hour.
        return [{"cause": "rule", "rule_id": "r_1", "source_id": SOURCE_ID, "state": "pending"}]

    monkeypatch.setattr(controls_store, "read_changes", read_changes)
    item = _item(
        source_name="chat", kind="slack", upstream_id=f"{CHANNEL}/{PARENT}", source_uri=uri
    )
    assert await _verify(item) == FreshUnavailable(reason="excluded")
    assert slack.requests == [] and asked == []


# --- rate limits and the budget ----------------------------------------------------------


async def test_a_throttled_thread_reads_rate_limited_with_the_wait(
    monkeypatch: pytest.MonkeyPatch,
    registry: dict[str, KnowledgeSource],
    upstream_budgets: FakeBudgets,
) -> None:
    slack = FakeSlack().install(monkeypatch)
    slack.channel(CHANNEL, "eng")
    slack.queue("conversations.replies", httpx.Response(429, headers={"Retry-After": "30"}))
    registry["chat"] = _source(
        "chat", kind="slack", items=[{"type": "channel", "id": CHANNEL, "read_from": ""}]
    )
    item = _item(
        source_name="chat",
        kind="slack",
        upstream_id=f"{CHANNEL}/{PARENT}",
        source_uri=slack_domain.thread_address(TEAM, CHANNEL, PARENT),
    )
    assert await _verify(item) == FreshUnavailable(reason="rate_limited", retry_after_s=30)
    # The budget learnt the wait: the next read sends nothing until it ends.
    assert await _verify(item) == FreshUnavailable(reason="rate_limited", retry_after_s=30)
    assert slack.methods() == ["conversations.replies"]


async def test_verify_draws_on_the_sync_key(
    upstream: _Upstream, registry: dict[str, KnowledgeSource], upstream_budgets: FakeBudgets
) -> None:
    src = registry["issues"] = _source(connection_id="")
    await _verify(_item())
    [scope] = upstream.scopes
    assert (scope.credential_id, scope.upstream) == source_draw.key_parts(src)
    assert scope.cls == "live"
    # A sync turn's 429 pauses the key: the read sends nothing while it lasts.
    credential_id, kind = source_draw.key_parts(src)
    with upstream_draw.scope(
        "acme", "sync", credential_id=credential_id, upstream=kind, principal="sync"
    ):
        await upstream_draw.observed(429, {"Retry-After": "40"})
    got = await _verify(_item())
    assert isinstance(got, FreshUnavailable) and got.reason == "rate_limited"
    assert got.retry_after_s is not None and 0 < got.retry_after_s <= 40
    assert upstream.calls == 1


async def test_a_reader_rate_limit_reads_rate_limited(
    upstream: _Upstream, registry: dict[str, KnowledgeSource]
) -> None:
    registry["issues"] = _source()
    upstream.script(ReadUnavailable("rate_limited", 12.0))
    assert await _verify(_item()) == FreshUnavailable(reason="rate_limited", retry_after_s=12)


# --- failures ----------------------------------------------------------------------------


async def test_a_transient_failure_is_tried_once_more(
    upstream: _Upstream, registry: dict[str, KnowledgeSource]
) -> None:
    registry["issues"] = _source()
    upstream.script(ReadUnavailable("unavailable"))
    assert await _verify(_item()) == FreshUnavailable(reason="unavailable")
    assert upstream.calls == 2


async def test_the_deadline_reads_deadline(
    upstream: _Upstream, registry: dict[str, KnowledgeSource]
) -> None:
    registry["issues"] = _source()
    upstream.script(ReadUnavailable("deadline"))
    assert await _verify(_item()) == FreshUnavailable(reason="deadline")
    upstream.script(TimeoutError())
    assert await _verify(_item()) == FreshUnavailable(reason="deadline")


async def test_a_credential_that_does_not_open_reads_unavailable(
    monkeypatch: pytest.MonkeyPatch, upstream: _Upstream, registry: dict[str, KnowledgeSource]
) -> None:
    registry["issues"] = _source()
    monkeypatch.setattr(sources, "credential_of", lambda src, warn=True: "")
    for _ in range(settings.live_breaker_failures + 1):
        assert await _verify(_item()) == FreshUnavailable(reason="unavailable")
    assert upstream.calls == 0
    # One source's credential says nothing of its upstream's health.
    assert broker._BREAKERS.get(("acme", SOURCE_ID)).state == "CLOSED"


async def test_a_source_store_that_cannot_be_read_reads_unavailable(
    monkeypatch: pytest.MonkeyPatch, upstream: _Upstream
) -> None:
    async def down(org: str, namespace: str, name: str) -> KnowledgeSource:
        raise ConnectionError("store detail")

    monkeypatch.setattr(read_item, "source", down)
    assert await _verify(_item()) == FreshUnavailable(reason="unavailable")
    assert upstream.calls == 0


# --- who may read ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "change",
    [
        {"kind": "notion"},  # another kind under the name
        {"credential_mode": "crawl"},
        {"credential_mode": "worker"},
    ],
)
async def test_a_source_that_cannot_reread_reads_no_binding(
    upstream: _Upstream, registry: dict[str, KnowledgeSource], change: dict[str, Any]
) -> None:
    registry["issues"] = replace(_source(), **change)
    assert await _verify(_item()) == FreshUnavailable(reason="no_binding")
    assert upstream.calls == 0


async def test_a_missing_source_or_reader_reads_no_binding(
    upstream: _Upstream, registry: dict[str, KnowledgeSource]
) -> None:
    assert await _verify(_item()) == FreshUnavailable(reason="no_binding")
    registry["issues"] = _source()
    assert await _verify(_item(kind="fixture_unknown")) == FreshUnavailable(reason="no_binding")
    assert upstream.calls == 0


async def test_an_address_its_reader_does_not_bind_reads_no_binding(
    monkeypatch: pytest.MonkeyPatch,
    registry: dict[str, KnowledgeSource],
    rows: list[dict[str, Any]],
) -> None:
    """A slack channel-day has no reader of its own: no leg runs and nothing is sent."""
    slack = FakeSlack().install(monkeypatch)
    registry["chat"] = _source(
        "chat", kind="slack", items=[{"type": "channel", "id": CHANNEL, "read_from": ""}]
    )
    item = _item(
        source_name="chat",
        kind="slack",
        upstream_id=f"{CHANNEL}/2026-03-01",
        source_uri=slack_domain.day_address(TEAM, CHANNEL, date(2026, 3, 1)),
    )
    assert await _verify(item) == FreshUnavailable(reason="no_binding")
    assert (slack.requests, rows) == ([], [])


async def test_a_namespace_the_caller_may_not_read_says_nothing(
    upstream: _Upstream, registry: dict[str, KnowledgeSource]
) -> None:
    registry["issues"] = _source()
    assert await _verify(_item(), team=False) == FreshUnavailable(reason="not_permitted")
    assert await _verify(_item(), org="other") == FreshUnavailable(reason="not_permitted")
    # A reach that cannot be read answers `unavailable` whatever its org, as a leg's does.
    for org in ("acme", "other", ""):
        got = await _verify(_item(), org=org, unreadable=True)
        assert got == FreshUnavailable(reason="unavailable")
    assert upstream.calls == 0


@pytest.fixture
def connected(
    monkeypatch: pytest.MonkeyPatch, registry: dict[str, KnowledgeSource], upstream: _Upstream
) -> KnowledgeSource:
    """A person's connected drive source, its copies in the mirror as every connected
    source's are, read through the fixture upstream. The owner has a verified identity
    and is their own canonical subject."""
    # The native readers register first, so the swap below only replaces gdrive's.
    read_item.reader_for("gdrive")
    monkeypatch.setitem(read_item.READERS, "gdrive", read_item.READERS[KIND])
    src = registry["drive"] = _source(
        "drive",
        kind="gdrive",
        access=MIRRORED_ACCESS,
        credential_mode="connected",
        owner_subject="alice@example.com",
        connection_id="conn-1",
    )

    async def own_subject(auth: Any) -> tuple[str, str]:
        if auth is None:
            raise AuthInsufficientError("a personal signed-in identity is required")
        return auth.org, auth.subject

    async def resolve_reader(org: str, subject: str) -> ReaderIdentity | None:
        return ReaderIdentity(subject, frozenset(), frozenset())

    async def canonical_subject(org: str, subject: str, **kw: Any) -> str:
        return subject

    monkeypatch.setattr(connected_accounts, "own_subject", own_subject)
    connect(monkeypatch, src)
    monkeypatch.setattr(source_access, "resolve_reader", resolve_reader)
    monkeypatch.setattr(source_access, "canonical_subject", canonical_subject)
    return src


@contextlib.contextmanager
def _signed_in(subject: str) -> Iterator[None]:
    """`subject` as the request's caller, a person; `own_subject` above reads it."""
    auth = AuthInfo(
        subject=subject,
        org="acme",
        namespaces=("team",),
        roles=(Role.VIEWER,),
        is_service_account=False,
    )
    token = context.current_auth_var.set(auth)
    try:
        yield
    finally:
        context.current_auth_var.reset(token)


async def _read_connected(subject: str) -> Fresh | FreshUnavailable:
    with _signed_in(subject), request_work.bind(request_work.begin()):
        return await _verify(_mirrored_item(), reader=subject)


async def test_a_connected_source_reads_for_its_owner_only(
    upstream: _Upstream, connected: KnowledgeSource, rows: list[dict[str, Any]]
) -> None:
    assert await _read_connected("bob@example.com") == FreshUnavailable(reason="not_permitted")
    assert upstream.calls == 0
    # A person's own account is read as their private work, inside a request.
    with _signed_in("alice@example.com"), request_work.bind(request_work.begin()):
        got = await _verify(_mirrored_item(), reader="alice@example.com")
        assert request_work.mirror_marked()
    assert isinstance(got, Fresh) and got.state == "present"
    assert isinstance(upstream.opts[0].credential, CheckedAccess)
    assert "locators" not in rows[-1]["subject"]


@pytest.mark.parametrize(
    "access",
    [
        None,  # the store withholds the share list
        AccessList(emails=("bob@example.com",)),  # shared with someone else
    ],
)
async def test_the_owner_passes_their_own_accounts_list(
    upstream: _Upstream, connected: KnowledgeSource, access: AccessList | None
) -> None:
    """Read through the owner's own account, the list admits the owner, as the sync
    writes it."""
    upstream.script(ItemRead("present", access=access))
    got = await _read_connected("alice@example.com")
    assert isinstance(got, Fresh) and got.state == "present"


async def test_a_connected_copy_is_judged_by_its_rules_in_the_mirror(
    monkeypatch: pytest.MonkeyPatch,
    upstream: _Upstream,
    connected: KnowledgeSource,
    rule_rows: list[dict[str, Any]],
) -> None:
    other = "https://docs.example.com/document/d/y/edit"
    _mirror_copy(monkeypatch, rule_rows, other)
    got = await _read_connected("alice@example.com")
    assert isinstance(got, Fresh) and got.state == "present"
    _mirror_copy(monkeypatch, rule_rows, _mirrored_item().source_uri)
    assert await _read_connected("alice@example.com") == FreshUnavailable(reason="excluded")
    assert upstream.calls == 1


async def test_a_headless_caller_reads_not_permitted(
    upstream: _Upstream, connected: KnowledgeSource
) -> None:
    assert await _verify(_mirrored_item()) == FreshUnavailable(reason="not_permitted")
    assert upstream.calls == 0


async def test_a_private_read_outside_a_request_reads_unavailable(
    upstream: _Upstream, connected: KnowledgeSource
) -> None:
    with _signed_in("alice@example.com"):
        got = await _verify(_mirrored_item(), reader="alice@example.com")
    assert got == FreshUnavailable(reason="unavailable")
    assert upstream.calls == 0


# --- a mirrored copy ---------------------------------------------------------------------


@pytest.fixture
def drive(monkeypatch: pytest.MonkeyPatch, registry: dict[str, KnowledgeSource]) -> dict[str, Any]:
    """A shared drive source whose copies sit in the namespace's mirror; `world` holds the
    file's current permissions, the caller's verified identity and the group evidence
    rows the store answers."""
    world: dict[str, Any] = {
        "permissions": [{"type": "user", "role": "reader", "emailAddress": "alice@example.com"}],
        "identity": ReaderIdentity(
            "alice@example.com", frozenset({"alice@example.com"}), frozenset({"example.com"})
        ),
        "groups": [],
    }
    registry["drive"] = _source("drive", kind="gdrive", access=MIRRORED_ACCESS)

    async def access_token(account: Any) -> str:
        return "token-acme"

    async def file_meta(token: Any, file_id: str) -> dict[str, Any]:
        await upstream_draw.draw()
        return {
            "id": file_id,
            "name": "Plan",
            "modifiedTime": "2026-03-01T09:00:00.000Z",
            "webViewLink": "https://docs.example.com/document/d/x/edit",
        }

    async def file_permissions(token: Any, file_id: str) -> list[dict[str, Any]] | None:
        return world["permissions"]

    async def resolve_reader(org: str, subject: str) -> ReaderIdentity | None:
        identity = world["identity"]
        if isinstance(identity, Exception):
            raise identity
        return identity

    async def group_members(org: str, groups: list[tuple[str, str, str]]) -> list[dict[str, Any]]:
        return world["groups"]

    monkeypatch.setattr(gdrive, "parse_service_account", lambda credential: object())
    monkeypatch.setattr(gdrive, "access_token", access_token)
    monkeypatch.setattr(gdrive, "file_meta", file_meta)
    monkeypatch.setattr(gdrive, "file_permissions", file_permissions)
    monkeypatch.setattr(source_access, "resolve_reader", resolve_reader)
    monkeypatch.setattr(access_store, "group_members", group_members)
    return world


def _mirror_copy(
    monkeypatch: pytest.MonkeyPatch, rule_rows: list[dict[str, Any]], address: str
) -> list[tuple[str, str]]:
    """The drive source's copy in the namespace's mirror, the mirror the registry row
    does not name, and a `document` rule on `address`; the (namespace, tag) of each
    copies read."""
    uri = _mirrored_item().source_uri
    reads: list[tuple[str, str]] = []

    async def mirrors_of(org: str, namespaces: list[str], **kwargs: Any) -> dict[str, str]:
        return {MIRROR: "team"}

    async def stored_copies(
        org: str, namespace: str, tag: str, uris: Sequence[str], **kwargs: Any
    ) -> dict[str, StoredItem]:
        reads.append((namespace, tag))
        copy = StoredItem(uri, "Plan", 1, {"ingested_from": FILE_ID}, "", False)
        return {u: copy for u in uris if u == uri}

    monkeypatch.setattr(mirrors, "mirrors_of", mirrors_of)
    monkeypatch.setattr(gov_store, "stored_copies", stored_copies)
    rule_rows[:] = [_rule_row("document", {"address": address}, source_kind="gdrive")]
    return reads


def _mirrored_item(**over: Any) -> FreshItem:
    values: dict[str, Any] = {
        "source_name": "drive",
        "kind": "gdrive",
        "upstream_id": FILE_ID,
        "stored_revision": "2026-03-01T09:00:00.000Z",
        "mirrored": True,
        "source_uri": f"https://docs.example.com/document/d/x/edit#{SOURCE_ID}",
        "copy_namespace": MIRROR,
        "source_id": SOURCE_ID,
    }
    return _item(**{**values, **over})


async def _read_mirrored(
    item: FreshItem, reader: str = "alice@example.com"
) -> Fresh | FreshUnavailable:
    with request_work.bind(request_work.begin()):
        return await _verify(item, reader=reader)


async def test_a_mirrored_copy_is_judged_by_its_rules_in_the_mirror(
    monkeypatch: pytest.MonkeyPatch, drive: dict[str, Any], rule_rows: list[dict[str, Any]]
) -> None:
    """The registry row names no mirror: the rules judge the copy where it lives."""
    item = _mirrored_item()
    reads = _mirror_copy(monkeypatch, rule_rows, "https://docs.example.com/document/d/y/edit")
    got = await _read_mirrored(item)
    assert isinstance(got, Fresh) and got.state == "present"
    _mirror_copy(monkeypatch, rule_rows, item.source_uri)
    assert await _read_mirrored(item) == FreshUnavailable(reason="excluded")
    assert reads == [(MIRROR, f"source-id:{SOURCE_ID}")]


async def test_a_mirrored_file_reads_for_a_reader_its_list_admits(
    drive: dict[str, Any], rows: list[dict[str, Any]]
) -> None:
    got = await _read_mirrored(_mirrored_item())
    assert isinstance(got, Fresh)
    assert (got.state, got.changed, got.title) == ("present", False, "Plan")
    # Private work: the row names neither the item nor its outcome.
    [row] = rows
    assert "locators" not in row["subject"]


@pytest.mark.parametrize(
    "world",
    [
        {"permissions": [{"type": "user", "role": "reader", "emailAddress": "bob@example.com"}]},
        {"permissions": None},  # the store withholds the list
        {"identity": ConnectionError("store detail")},  # the identity cannot be read
        {"identity": None},  # no verified identity
    ],
)
async def test_a_mirrored_file_the_caller_may_no_longer_read_reads_no_access(
    drive: dict[str, Any], world: dict[str, Any], asked: list[tuple[str, bool]]
) -> None:
    drive.update(world)
    got = await _read_mirrored(_mirrored_item(range=(0, 10)))
    assert isinstance(got, Fresh)
    assert got.model_dump(exclude={"read_at"}) == {
        "changed": False,
        "state": "no_access",
        "revision": None,
        "source_modified_at": None,
        "status": None,
        "title": None,
        "permalink": None,
        "text": None,
    }
    assert asked == []


@pytest.mark.parametrize(
    ("reader", "identity"),
    [("alice@example.com", None), ("", None)],  # no verified identity; no person at all
)
async def test_a_file_open_to_anyone_reads_for_a_caller_with_no_identity(
    drive: dict[str, Any], reader: str, identity: ReaderIdentity | None
) -> None:
    """As a mirror read serves it: only a list open to anyone admits no identity."""
    drive["permissions"] = [{"type": "anyone", "role": "reader", "allowFileDiscovery": True}]
    drive["identity"] = identity
    got = await _read_mirrored(_mirrored_item(), reader=reader)
    assert isinstance(got, Fresh) and got.state == "present"


def _group_evidence(*, age_s: float = 0, **over: Any) -> dict[str, Any]:
    """The source's evidence, read `age_s` ago, that `eng@example.com` lists alice."""
    row = {
        "namespace": MIRROR,
        "source_id": SOURCE_ID,
        "group": "eng@example.com",
        "members": [" Alice@example.com"],
        "read_at": datetime.now(UTC) - timedelta(seconds=age_s),
        "deleted": False,
    }
    return {**row, **over}


@pytest.mark.parametrize(
    ("evidence", "state"),
    [
        ({}, "present"),
        ({"age_s": 3601}, "no_access"),  # read past `knowledge_source_acl_stale_seconds`
        ({"deleted": True}, "no_access"),
        ({"source_id": EARLIER_SOURCE_ID}, "no_access"),  # another registration's group
    ],
)
async def test_a_file_shared_with_a_group_reads_only_on_fresh_evidence_of_membership(
    monkeypatch: pytest.MonkeyPatch,
    drive: dict[str, Any],
    evidence: dict[str, Any],
    state: str,
) -> None:
    """As a mirror read admits a copy: by the source's own evidence, read within the stale
    bound and not deleted, that the group lists the caller."""
    monkeypatch.setattr(settings, "knowledge_source_acl_stale_seconds", 3600)
    drive["permissions"] = [{"type": "group", "role": "reader", "emailAddress": "eng@example.com"}]
    drive["groups"] = [_group_evidence(**evidence)]
    got = await _read_mirrored(_mirrored_item())
    assert isinstance(got, Fresh) and got.state == state


async def test_a_mirrored_copy_of_an_earlier_source_reads_no_binding(
    drive: dict[str, Any],
) -> None:
    got = await _read_mirrored(_mirrored_item(source_id=EARLIER_SOURCE_ID))
    assert got == FreshUnavailable(reason="no_binding")
