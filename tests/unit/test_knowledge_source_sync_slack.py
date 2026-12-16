"""The sync turn of a `slack` source past its channel check: threads and channel-days
written with turn maps and permalinks, leg 1 and the walk, the two answers a deletion
needs, moved messages, the purge queues, stopped channels, the reply rounds and the
errors that end one channel's legs, over a fake Slack (`tests.unit.slack_fake`) and
recording fakes of the document store."""

from __future__ import annotations

import asyncio
import dataclasses
import inspect
import json
import time
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, Literal

import httpx
import pytest

from server.code.app.index import pass_budget
from server.code.app.index.pass_budget import PassBudget
from server.knowledge.app import document_state, source_sync, source_sync_slack
from server.knowledge.app.document_removals import RemoveResult
from server.knowledge.domain import slack as slack_domain
from server.knowledge.domain.discussion import DiscussionItem, TurnMap
from server.knowledge.domain.legal_holds import HeldSet, HoldsUnreadable, held_set_of
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import document_purge
from server.knowledge.store.document_purge import PurgeResult
from server.settings import settings
from tests.unit.clock_fake import ManualClock
from tests.unit.slack_fake import TEAM, TOKEN
from tests.unit.test_knowledge_source_slack import (
    DESIGN,
    LEADERSHIP,
    RANDOM,
    T0,
    _added,
    _detail,
    _turn,
    _World,
)
from tests.unit.test_knowledge_source_slack import fake as fake  # the fixtures
from tests.unit.test_knowledge_source_slack import world as world

ANA, BEN = "U0000ANA1", "U0000BEN1"
DAY = T0.replace(hour=12)  # 13 Dec 2026, after the channel's read_from
METADATA_KEYS = {
    "source_item_type",
    "source_team_id",
    "source_channel_id",
    "source_channel_name",
    "source_first_message_at",
    "source_message_count",
    "source_last_message_ts",
    "source_reply_count",
    "source_listing_sha256",
    "read_at",
    "text_sha256",
}


class _Docs:
    """The documents the turn writes, removes, retires and purges, read back as
    `store.every_copy` reads them, each written version's text kept until a purge drops
    it; and the copies whose delivery to ClickHouse is owed under the Postgres
    authority (`documents.copies_owed`)."""

    def __init__(self) -> None:
        self.rows: dict[str, dict[str, str]] = {}
        self.heads: dict[str, document_state.HeadFacts] = {}
        self.maps: dict[tuple[str, int], TurnMap] = {}
        # Per address, the text of each version still stored, by revision.
        self.versions: dict[str, dict[int, str]] = {}
        self.items: list[tuple[dict[str, Any], DiscussionItem, dict[str, Any]]] = []
        self.removals: list[tuple[str, list[str]]] = []
        self.retired: list[str] = []
        self.purges: list[dict[str, Any]] = []
        self.held: HeldSet | Exception = held_set_of([])
        # The addresses whose removal a hold deferred, as `deferred_uris` reads them.
        self.deferred: set[str] = set()
        self.deferred_reads = 0
        self.owed: list[str] = []
        self.owed_asked: list[tuple[str, str, str, int]] = []
        self.calls: list[str] = []
        self.owed_error: Exception | None = None
        self.heads_error: Exception | None = None
        self.maps_error: Exception | None = None
        self.purge_error: Exception | None = None
        self.purge_left: set[str] = set()
        self.purge_unremoved: set[str] = set()

    async def every_copy(self, org: str, namespace: str, tag: str) -> list[dict[str, str]]:
        self.calls.append("every_copy")
        return [dict(r) for r in self.rows.values()]

    async def write_item(
        self, src: KnowledgeSource, f: Any, item: DiscussionItem, **kw: Any
    ) -> bool:
        uri, md = item.meta.address, dict(item.metadata)
        self.items.append((dict(f), item, kw))
        head = self.heads.get(uri)
        revision = (head.revision if head else 0) + 1
        doc_id = head.doc_id if head and not head.deleted else f"doc-{len(self.items)}"
        self.heads[uri] = document_state.HeadFacts(0, False, None, "-", doc_id, revision, {}, ())
        self.maps[(uri, revision)] = item.turn_map
        self.versions.setdefault(uri, {})[revision] = item.text
        self.rows[uri] = _row(uri, str(f["id"]), str(f["modifiedTime"]), md)
        return True

    def put(self, uri: str, file_id: str) -> None:
        """A stored thread written by an earlier turn."""
        md = {
            "read_at": source_sync.stamp_of(T0),
            "text_sha256": "",
            "source_message_count": 2,
            "source_reply_count": 1,
            "source_last_message_ts": file_id.split("/")[-1],
            "source_first_message_at": T0.isoformat(),
            "source_listing_sha256": "",
        }
        self.rows[uri] = _row(uri, file_id, source_sync.stamp_of(T0), md)
        self.heads[uri] = document_state.HeadFacts(0, False, None, "-", f"d-{uri}", 1, {}, ())

    def _gone(self, uri: str) -> None:
        self.rows.pop(uri, None)
        if (head := self.heads.get(uri)) is not None:
            self.heads[uri] = head._replace(deleted=True)

    async def head_facts(self, org: str, ns: str, keys: Any) -> dict[str, Any]:
        if self.heads_error is not None:
            raise self.heads_error
        return {k: self.heads[k] for k in keys if k in self.heads}

    async def turn_maps(self, org: str, ns: str, pairs: Any) -> dict[tuple[str, int], TurnMap]:
        if self.maps_error is not None:
            raise self.maps_error
        return {p: self.maps[p] for p in pairs if p in self.maps}

    async def copies_owed(
        self,
        org: str,
        namespace: str,
        prefix: str,
        actor: str,
        after: str,
        limit: int,
        *,
        tombstones: bool = False,
    ) -> list[str]:
        self.calls.append("copies_owed")
        self.owed_asked.append((prefix, actor, after, limit))
        if self.owed_error is not None:
            raise self.owed_error
        return [u for u in self.owed if u.startswith(prefix)][:limit]

    async def privacy_remove(self, org: str, ns: str, uris: Any, **kw: Any) -> RemoveResult:
        held = kw["held"]
        self.removals.append((kw["cause"], list(uris)))
        out = RemoveResult()
        for uri in uris:
            if held.covers(kw["source"].name, uri):
                self.deferred.add(uri)  # the removal record a hold keeps back
                out.deferred.append(uri)
            else:
                self._gone(uri)
                out.removed.append(uri)
        return out

    async def deferred_uris(self, org: str, ns: str, *, source_name: str) -> set[str]:
        self.deferred_reads += 1
        return set(self.deferred)

    async def retire(self, src: KnowledgeSource, uri: str) -> bool:
        self.retired.append(uri)
        self._gone(uri)
        return True

    async def purge(
        self,
        org: str,
        namespace: str,
        uris: Sequence[str],
        *,
        below_revision: Mapping[str, int] | None = None,
        removed_doc_ids: Mapping[str, Collection[str]] | None = None,
        removed_at: Mapping[str, datetime] | None = None,
        vectors: Literal["now", "window"],
        due_by: datetime | None = None,
        ch: Any = None,
    ) -> PurgeResult:
        """`document_purge.purge_documents`, keyword for keyword: each version below an
        address's floor goes, or every version of an address purged whole."""
        if self.purge_error is not None:
            raise self.purge_error
        asked = {
            "below_revision": below_revision,
            "removed_doc_ids": removed_doc_ids,
            "removed_at": removed_at,
            "due_by": due_by,
        }
        self.purges.append(
            {"uris": list(uris), **{k: v for k, v in asked.items() if v is not None}}
            | {"vectors": vectors}
        )
        for uri in uris:
            floor = below_revision.get(uri) if below_revision is not None else None
            kept = self.versions.get(uri, {})
            for revision in [r for r in kept if floor is None or r < floor]:
                del kept[revision]
                self.maps.pop((uri, revision), None)
        done = [u for u in uris if u not in self.purge_left | self.purge_unremoved]
        unremoved = [u for u in uris if u in self.purge_unremoved]
        left = [u for u in uris if u not in done]
        return PurgeResult(done=done, left=left, statements=1, unremoved=unremoved)

    async def held_set(self, org: str, ns: str) -> HeldSet:
        if isinstance(self.held, Exception):
            raise self.held
        return self.held

    def written(self) -> list[str]:
        return [item.meta.address for _, item, _ in self.items]


def _row(uri: str, file_id: str, revision: str, md: Mapping[str, Any]) -> dict[str, str]:
    """A stored copy as `store.every_copy` reads it back."""
    return {
        "source_uri": uri,
        "file_id": file_id,
        "source_revision": revision,
        "read_at": md["read_at"],
        "text_sha256": md["text_sha256"],
        "message_count": str(md["source_message_count"]),
        "reply_count": str(md["source_reply_count"]),
        "last_message_ts": md["source_last_message_ts"],
        "first_message_at": md["source_first_message_at"],
        "listing_sha256": md["source_listing_sha256"],
        "searchable": "1",
    }


@pytest.fixture
def docs(world: _World, monkeypatch: pytest.MonkeyPatch) -> _Docs:
    d = _Docs()
    world.store.every_copy = d.every_copy  # type: ignore[attr-defined]
    world.slack.users[ANA] = {"id": ANA, "real_name": "Ana Lima", "profile": {"email": "a@x.io"}}
    world.slack.users[BEN] = {"id": BEN, "real_name": "Ben Ode", "profile": {}}
    m = source_sync_slack
    monkeypatch.setattr(m.discussion_writes, "write_item", d.write_item)
    monkeypatch.setattr(m.document_state, "head_facts", d.head_facts)
    monkeypatch.setattr(m.discussion_turns, "turn_maps", d.turn_maps)
    monkeypatch.setattr(m.document_removals, "privacy_remove", d.privacy_remove)
    monkeypatch.setattr(m.document_removals, "deferred_uris", d.deferred_uris)
    monkeypatch.setattr(m.documents, "copies_owed", d.copies_owed)
    monkeypatch.setattr(m.document_purge, "purge_documents", d.purge)
    monkeypatch.setattr(m.legal_holds, "held_set", d.held_set)
    monkeypatch.setattr(source_sync, "retire", d.retire)

    async def _current(src: KnowledgeSource) -> KnowledgeSource:
        return src

    async def _free(src: KnowledgeSource, uri: str) -> bool:
        return True

    monkeypatch.setattr(source_sync, "require_current", _current)
    monkeypatch.setattr(source_sync, "_may_write", _free)
    return d


def _ts(at: datetime) -> str:
    return slack_domain.ts_of(at)


def _msg(at: datetime, text: str, user: str = ANA, **kw: Any) -> dict[str, Any]:
    return {"type": "message", "ts": _ts(at), "user": user, "text": text, **kw}


def _thread(world: _World, cid: str, at: datetime, replies: list[datetime]) -> str:
    """A thread started at `at` with a reply at each of `replies`; its ts."""
    ts = _ts(at)
    latest = _ts(replies[-1]) if replies else ts
    parent = _msg(at, "the plan", thread_ts=ts, reply_count=len(replies), latest_reply=latest)
    world.slack.messages.setdefault(cid, []).append(parent)
    world.slack.threads[(cid, ts)] = [parent] + [
        _msg(r, f"reply {i}", BEN, thread_ts=ts) for i, r in enumerate(replies)
    ]
    return ts


def _drop_reply(world: _World, cid: str, ts: str, index: int) -> None:
    thread = world.slack.threads[(cid, ts)]
    del thread[index + 1]
    parent = thread[0]
    parent["reply_count"] = len(thread) - 1
    parent["latest_reply"] = thread[-1]["ts"]


def _thread_uri(cid: str, ts: str) -> str:
    return slack_domain.thread_address(TEAM, cid, ts)


def _day_uri(cid: str, at: datetime) -> str:
    return slack_domain.day_address(TEAM, cid, at.date())


def _requests_of(world: _World, method: str) -> list[httpx.Request]:
    return [r for r in world.slack.requests if r.url.path.endswith(method)]


# ---- what is written --------------------------------------------------------------------


def test_a_thread_and_a_channel_day_are_written_with_turn_maps_and_permalinks(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    ts = _thread(world, DESIGN, DAY, [DAY + timedelta(minutes=5), DAY + timedelta(days=1)])
    world.slack.messages[DESIGN] += [
        _msg(DAY + timedelta(hours=1), "standup at ten"),
        _msg(DAY + timedelta(hours=2), "see <@U0000BEN1>", BEN),
    ]
    result = _turn(world, src, monkeypatch)
    assert result.status == "ok"
    # No request names a channel the source does not hold.
    named = {r.url.params.get("channel") for r in world.slack.requests} - {None}
    assert named == {DESIGN} and not {LEADERSHIP, RANDOM} & named
    assert docs.written() == [_thread_uri(DESIGN, ts), _day_uri(DESIGN, DAY)]
    (f, thread, kw), (g, day, day_kw) = docs.items
    assert f["name"] == thread.title == "#design · thread started 12:00 UTC · 13 Dec 2026"
    assert f["webViewLink"] == slack_domain.permalink("https://acme.slack.com/", DESIGN, ts)
    assert f["modifiedTime"] == source_sync.stamp_of(DAY + timedelta(days=1))
    assert thread.meta.item_time == DAY + timedelta(days=1)
    assert set(thread.metadata) == METADATA_KEYS | {"source_thread_ts"}
    assert kw == {"ingested_format": "slack", "description": "Slack thread in #design"}
    assert thread.metadata["source_reply_count"] == 2
    assert [t.turn_id for t in thread.turn_map.turns] == [1, 2, 3]
    assert "the plan" not in json.dumps(dict(thread.metadata))
    assert g["name"] == "#design · messages of 13 Dec 2026"
    assert day.text.startswith("# 13 Dec 2026 UTC") and "@Ben Ode" in day.text
    assert set(day.metadata) == METADATA_KEYS | {"source_day"}
    assert day_kw["description"] == "Slack messages in #design"
    assert day.meta.item_rules_only


def test_the_first_reading_starts_at_the_read_floor(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    floor = slack_domain.read_floor(T0.isoformat(), 30)
    assert floor is not None
    before = _thread(world, DESIGN, floor - timedelta(seconds=1), [floor])
    after = _thread(world, DESIGN, floor + timedelta(seconds=1), [floor + timedelta(minutes=1)])
    _turn(world, src, monkeypatch)
    oldest = {r.url.params["oldest"] for r in _requests_of(world, "conversations.history")}
    assert _ts(floor) in oldest
    assert _thread_uri(DESIGN, after) in docs.written()
    assert _thread_uri(DESIGN, before) not in docs.written()


def test_an_unchanged_listing_writes_nothing_and_reads_no_replies_or_names(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    _thread(world, DESIGN, DAY, [DAY + timedelta(minutes=5)])
    world.slack.messages[DESIGN].append(_msg(DAY + timedelta(hours=1), "hello"))
    _turn(world, src, monkeypatch)
    written = len(docs.items)
    world.advance(900)
    quiet = _turn(world, src, monkeypatch)
    assert quiet.status == "ok" and len(docs.items) == written
    assert "users.info" not in world.slack.methods()
    # The one replies read is the reply round's, never the listing's.
    assert world.slack.methods() == [
        "auth.test",
        "users.conversations",
        "conversations.history",
        "conversations.replies",
    ]


def test_a_thread_that_only_grew_waits_an_hour_in_leg_1(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    start = world.now[0] - timedelta(hours=1)
    ts = _thread(world, DESIGN, start, [start + timedelta(minutes=1)])
    _turn(world, src, monkeypatch)
    world.advance(900)
    reply = _msg(world.now[0], "one more", BEN, thread_ts=ts)
    world.slack.threads[(DESIGN, ts)].append(reply)
    parent = world.slack.threads[(DESIGN, ts)][0]
    parent.update(reply_count=2, latest_reply=reply["ts"])
    held = _turn(world, src, monkeypatch)
    assert held.skipped == 1 and not _requests_of(world, "conversations.replies")
    world.advance(3600)
    _turn(world, src, monkeypatch)
    assert docs.items[-1][1].metadata["source_reply_count"] == 2


# ---- deletions --------------------------------------------------------------------------


def test_a_thread_gone_from_slack_is_removed_on_two_answers(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    kept = _thread(world, DESIGN, DAY, [DAY + timedelta(minutes=5)])
    gone = _thread(world, DESIGN, DAY + timedelta(hours=1), [DAY + timedelta(hours=2)])
    _turn(world, src, monkeypatch)
    # Both parents leave the listing; Slack still answers for one of the threads.
    world.slack.messages[DESIGN] = []
    del world.slack.threads[(DESIGN, gone)]
    world.advance(900)
    result = _turn(world, src, monkeypatch)
    assert docs.removals == [("store_deleted", [_thread_uri(DESIGN, gone)])]
    assert result.removed == 1 and _thread_uri(DESIGN, kept) in docs.rows
    asked = [r.url.params for r in _requests_of(world, "conversations.replies")]
    assert sorted(p["ts"] for p in asked if p["limit"] == "1") == sorted([kept, gone])


def test_a_deleted_reply_rewrites_the_thread_and_purges_its_older_versions_an_hour_later(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    ts = _thread(world, DESIGN, DAY, [DAY + timedelta(minutes=5), DAY + timedelta(minutes=9)])
    _turn(world, src, monkeypatch)
    _drop_reply(world, DESIGN, ts, 0)
    world.advance(900)
    turn_at = world.now[0]
    _turn(world, src, monkeypatch)
    uri = _thread_uri(DESIGN, ts)
    queued = json.loads(world.store.states["eng-slack"]["detail"])["slack_purge_below"]
    assert queued == {uri: [2, turn_at.replace(microsecond=0).isoformat()]}
    assert docs.purges == []  # younger than an hour
    world.advance(3601)
    _turn(world, src, monkeypatch)
    assert docs.purges == [{"uris": [uri], "below_revision": {uri: 2}, "vectors": "window"}]
    detail = json.loads(world.store.states["eng-slack"]["detail"])
    assert detail["slack_purge_below"] == {}


def test_a_day_whose_only_message_moved_into_a_thread_is_retired_and_purged_whole(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    first = _msg(DAY, "lunch?")
    world.slack.messages[DESIGN] = [first]
    _turn(world, src, monkeypatch)
    day = _day_uri(DESIGN, DAY)
    assert docs.written() == [day]
    doc_id = docs.heads[day].doc_id
    # A reply makes the message a thread parent.
    first.update(thread_ts=first["ts"], reply_count=1, latest_reply=_ts(DAY + timedelta(hours=1)))
    world.slack.threads[(DESIGN, first["ts"])] = [
        first,
        _msg(DAY + timedelta(hours=1), "yes", BEN, thread_ts=first["ts"]),
    ]
    world.advance(900)
    result = _turn(world, src, monkeypatch)
    assert _thread_uri(DESIGN, first["ts"]) in docs.written()
    assert docs.retired == [day] and docs.removals == [] and result.removed == 1
    whole = json.loads(world.store.states["eng-slack"]["detail"])["slack_purge_whole"]
    assert list(whole) == [day] and whole[day][0] == doc_id
    world.advance(3601)
    _turn(world, src, monkeypatch)
    (purge,) = docs.purges
    assert purge["uris"] == [day] and purge["removed_doc_ids"] == {day: {doc_id}}
    assert purge["vectors"] == "window" and "below_revision" not in purge
    assert purge["removed_at"][day].tzinfo is None


def test_a_day_that_lost_a_message_with_no_thread_in_its_span_is_removed(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    world.slack.messages[DESIGN] = [_msg(DAY, "temporary")]
    _turn(world, src, monkeypatch)
    world.slack.messages[DESIGN] = []
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert docs.removals == [("store_deleted", [_day_uri(DESIGN, DAY)])]
    reread = [
        r for r in _requests_of(world, "conversations.history") if "inclusive" in r.url.params
    ]
    assert reread and reread[0].url.params["oldest"] == _ts(slack_domain.day_start(DAY.date()))


# ---- stopped channels and holds ---------------------------------------------------------


def test_a_private_channel_s_documents_are_removed_then_its_removal_settles(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    ts = _thread(world, DESIGN, DAY, [DAY + timedelta(minutes=5)])
    _turn(world, src, monkeypatch)
    world.slack.channel(DESIGN, "design", private=True)
    world.advance(900)
    second = _turn(world, src, monkeypatch)
    assert docs.removals == [("channel_change", [_thread_uri(DESIGN, ts)])]
    entry = second.kind_state["slack_channels"][DESIGN]
    assert (entry["status"], entry["removal"]) == ("channel_private", "")
    world.advance(900)
    third = _turn(world, src, monkeypatch)
    assert len(docs.removals) == 1
    assert third.kind_state["slack_channels"][DESIGN]["removal"] == "done"
    assert "conversations.history" not in world.slack.methods()


def test_holds_the_turn_itself_cannot_read_remove_nothing_while_it_still_writes(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The turn's own read, after the gate read them: holds the gate cannot read block the
    # turn before it starts (test_knowledge_source_sync.py).
    src = _added(world)
    gone = _thread(world, DESIGN, DAY, [DAY + timedelta(minutes=5)])
    _turn(world, src, monkeypatch)
    world.slack.messages[DESIGN] = [_msg(DAY + timedelta(hours=3), "new")]
    del world.slack.threads[(DESIGN, gone)]
    docs.held = HoldsUnreadable("holds unread")
    world.advance(900)
    result = _turn(world, src, monkeypatch)
    assert result.status == "ok" and docs.removals == [] and docs.retired == []
    assert docs.written()[-1] == _day_uri(DESIGN, DAY)
    docs.held = held_set_of([])
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert docs.removals == [("store_deleted", [_thread_uri(DESIGN, gone)])]


def test_a_channel_dropped_from_the_source_has_its_documents_retired(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    ts = _thread(world, DESIGN, DAY, [DAY + timedelta(minutes=5)])
    _turn(world, src, monkeypatch)
    other = {"type": "channel", "id": LEADERSHIP, "read_from": T0.isoformat()}
    moved = dataclasses.replace(src, items=[other])
    world.advance(900)
    _turn(world, moved, monkeypatch)
    assert docs.retired == [_thread_uri(DESIGN, ts)]


# ---- errors -----------------------------------------------------------------------------


def test_one_channel_s_failure_ends_only_its_legs(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    links = [f"https://acme.slack.com/archives/{c}" for c in (DESIGN, LEADERSHIP)]
    src = _added(world, links=links)
    world.slack.messages[LEADERSHIP] = [_msg(DAY, "budget")]
    world.slack.queue("conversations.history", httpx.Response(503))
    result = _turn(world, src, monkeypatch)
    assert result.status == "failed" and "http_503" in result.error
    assert docs.written() == [_day_uri(LEADERSHIP, DAY)]
    design = [r for r in _requests_of(world, "conversations.history")]
    assert sum(r.url.params["channel"] == DESIGN for r in design) == 1  # not walked
    entries = result.kind_state["slack_channels"]
    assert entries[LEADERSHIP]["walked_at"] and not entries[DESIGN]["walked_at"]


def test_an_unexpected_error_keeps_the_turn_s_state(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)

    async def _boom(t: Any) -> None:
        raise RuntimeError("boom")

    monkeypatch.setattr(source_sync_slack, "_recheck", _boom)
    result = _turn(world, src, monkeypatch)
    assert (result.status, result.error) == ("failed", "RuntimeError")
    assert result.kind_state["slack_channels"][DESIGN]["since"]
    assert "slack_channel_cursor" in result.kind_state

    async def _gone(t: Any) -> None:
        raise source_sync.SourceGone("removed")

    monkeypatch.setattr(source_sync_slack, "_recheck", _gone)
    with pytest.raises(source_sync.SourceGone):
        _turn(world, src, monkeypatch)


def test_a_rate_limit_in_a_listing_ends_the_turn_and_records_when_to_ask_again(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    world.slack.queue("conversations.history", httpx.Response(429, headers={"Retry-After": "60"}))
    result = _turn(world, src, monkeypatch)
    assert result.status == "rate_limited"
    assert result.kind_state["next_due_at"] == (world.now[0] + timedelta(seconds=60)).isoformat()


def test_a_thread_past_the_message_bound_is_given_up(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    replies = [DAY + timedelta(seconds=i + 1) for i in range(source_sync_slack.MAX_ITEM_MESSAGES)]
    ts = _thread(world, DESIGN, DAY, replies)
    result = _turn(world, src, monkeypatch)
    assert result.reasons == {"too_large": 1}
    assert result.waits[f"{DESIGN}/{ts}"][2] == "too_large"
    assert docs.items == []


# ---- the reply rounds -------------------------------------------------------------------


def test_the_reply_round_rereads_an_older_thread_and_rewrites_an_edited_reply(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    old = world.now[0] - timedelta(days=10)
    ts = _thread(world, DESIGN, old, [old + timedelta(minutes=5)])
    _turn(world, src, monkeypatch)
    assert docs.written() == [_thread_uri(DESIGN, ts)]
    world.slack.threads[(DESIGN, ts)][1]["text"] = "reply edited"
    world.advance(900)
    result = _turn(world, src, monkeypatch)
    assert [r.url.params["ts"] for r in _requests_of(world, "conversations.replies")] == [ts]
    assert "reply edited" in docs.items[-1][1].text
    assert result.kind_state["slack_old_reply_edits_reflected_at"]
    assert result.kind_state["slack_reply_edits_reflected_at"]  # an empty round is served


def test_the_quota_spreads_a_round_over_its_target_at_the_measured_spacing() -> None:
    def turn_with(gap: float, started: str = "") -> Any:
        rounds = {k: source_sync_slack._round_state({"started": started}) for k in ("r",)}
        return dataclasses.make_dataclass("T", ["rounds", "now", "gap_s"])(rounds, T0, gap)

    recent = [{"source_uri": f"slack://T/C/{i:05d}"} for i in range(4000)]
    older = [{"source_uri": f"slack://T/C/{i:05d}"} for i in range(6720)]
    t = turn_with(900.0)
    assert source_sync_slack._quota(t, "r", recent, target_s=20 * 3600) == 50
    assert source_sync_slack._quota(t, "r", older, target_s=7 * 86400, least=5) == 10
    late = turn_with(1200.0, (T0 - timedelta(hours=10)).isoformat())
    assert source_sync_slack._quota(late, "r", recent[:2000], target_s=20 * 3600) == 67


def test_the_served_reply_time_is_the_mark_at_or_before_the_cursor() -> None:
    marks: list[list[str]] = []
    for i in range(30):
        source_sync_slack._mark(marks, f"u{i:02d}", f"t{i:02d}")
    assert len(marks) <= source_sync_slack.RECHECK_MARKS
    source_sync_slack._mark(marks, "u99", marks[-1][1])
    assert marks[-1][0] == "u99"
    r = {"prev_started": "t00", "prev_marks": [["b", "t01"], ["d", "t02"]], "after": "c"}
    assert source_sync_slack._checked_at(r) == "t01"
    assert source_sync_slack._checked_at({**r, "after": ""}) == "t00"
    assert source_sync_slack._checked_at({**r, "prev_started": ""}) == ""


def test_a_walk_s_start_retries_its_channel_s_given_up_items_once() -> None:
    result = source_sync.TurnResult()
    spent = source_sync._WAIT_PASSES
    result.waits = {
        f"{DESIGN}/1.000001": ["r", spent, "http_503"],
        f"{DESIGN}/2.000002": ["r", spent, "too_large"],
        f"{LEADERSHIP}/3.000003": ["r", spent, "http_503"],
    }
    t = dataclasses.make_dataclass("T", ["entries", "now", "result"])(
        {DESIGN: slack_domain.channel_entry()}, T0, result
    )
    source_sync_slack._begin_walk(t, DESIGN)
    assert result.waits[f"{DESIGN}/1.000001"][1] == spent - 1
    assert result.waits[f"{DESIGN}/2.000002"][1] == spent
    assert result.waits[f"{LEADERSHIP}/3.000003"][1] == spent


def test_a_given_up_thread_is_fetched_once_more_after_its_channel_s_next_walk_starts(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a given-up item is fetched again before its channel's next walk, or
    more than once after it starts: three failed passes give it up, a fourth leaves it
    alone, and the walk's grant lets the next listing fetch and write it."""
    src = _added(world)
    ts = _thread(world, DESIGN, DAY, [DAY + timedelta(minutes=5)])
    fid, passes = f"{DESIGN}/{ts}", source_sync._WAIT_PASSES
    for _ in range(passes):
        world.slack.queue("conversations.replies", httpx.Response(503))
    statuses = []
    for _ in range(passes):
        statuses.append(_turn(world, src, monkeypatch).status)
        world.advance(900)
    assert statuses == ["failed"] * (passes - 1) + ["ok"]
    left = _turn(world, src, monkeypatch)
    assert left.status == "ok" and not _requests_of(world, "conversations.replies")
    assert left.waits[fid][1] == passes and docs.items == []
    world.advance(settings.knowledge_source_sync_full_interval_seconds)
    walk = _turn(world, src, monkeypatch)
    fetches = len(_requests_of(world, "conversations.replies"))
    assert walk.waits[fid][1] == passes - 1
    world.advance(900)
    after = _turn(world, src, monkeypatch)
    fetches += len(_requests_of(world, "conversations.replies"))
    assert fetches == 1 and fid not in after.waits
    assert docs.written() == [_thread_uri(DESIGN, ts)]


# ---- names and lanes --------------------------------------------------------------------


def test_names_are_read_once_and_an_email_only_with_its_scope(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    world.slack.messages[DESIGN] = [_msg(DAY, "hi")]
    _turn(world, src, monkeypatch)
    ((_, day, _),) = docs.items
    assert [(p.name, p.email) for p in day.turn_map.participants] == [("Ana Lima", "a@x.io")]
    world.slack.messages[DESIGN].append(_msg(DAY + timedelta(hours=1), "again"))
    world.advance(4000)
    _turn(world, src, monkeypatch)
    assert not _requests_of(world, "users.info")  # cached
    world.slack.scopes = "channels:history,channels:read,users:read"
    world.slack.messages[DESIGN].append(_msg(DAY + timedelta(hours=2), "third"))
    world.advance(4000)
    _turn(world, src, monkeypatch)
    assert len(_requests_of(world, "users.info")) == 1  # the key without the email
    assert [p.email for p in docs.items[-1][1].turn_map.participants] == [""]


def test_a_day_whose_name_lookup_failed_stores_no_listing_key_and_is_written_again(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a day written with a member's id in place of a name that could not be
    looked up keeps its listing key: the next listing would skip it and keep the id."""
    src = _added(world)
    world.slack.messages[DESIGN] = [_msg(DAY, "hi")]
    world.slack.queue("users.info", httpx.Response(503))
    _turn(world, src, monkeypatch)
    ((_, day, _),) = docs.items
    assert day.metadata["source_listing_sha256"] == ""
    assert [p.name for p in day.turn_map.participants] == [ANA]
    world.advance(4000)
    _turn(world, src, monkeypatch)
    assert docs.written() == [_day_uri(DESIGN, DAY)] * 2
    again = docs.items[-1][1]
    assert again.metadata["source_listing_sha256"]
    assert [p.name for p in again.turn_map.participants] == ["Ana Lima"]


def test_sources_of_one_token_share_a_lane(world: _World, monkeypatch: pytest.MonkeyPatch) -> None:
    src = _added(world)
    other = dataclasses.replace(src, name="other-slack")
    monkeypatch.setattr(source_sync_slack.source_ops, "credential_of", lambda s, **kw: TOKEN)
    assert source_sync_slack.lane_of(src) == source_sync_slack.lane_of(other)
    monkeypatch.setattr(source_sync_slack.source_ops, "credential_of", lambda s, **kw: "")
    assert source_sync_slack.lane_of(src).startswith("src:")


def test_a_turn_with_its_share_spent_lists_nothing(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    monkeypatch.setattr(source_sync_slack, "SLACK_TURN_SHARE", 0.0)
    result = _turn(world, src, monkeypatch)
    assert result.status == "ok" and "conversations.history" not in world.slack.methods()


def _share_clock(monkeypatch: pytest.MonkeyPatch) -> tuple[ManualClock, float]:
    """The clock a turn's share is measured on, moved only by the test, and the share's
    seconds under `_turn`'s 450 s window."""
    clock = ManualClock(t=time.monotonic())
    fake = SimpleNamespace(monotonic=clock.monotonic)
    monkeypatch.setattr(pass_budget, "time", fake)
    monkeypatch.setattr(source_sync_slack, "time", fake)
    return clock, source_sync_slack.SLACK_TURN_SHARE * 450.0


def test_leg_1_stops_with_half_the_share_left_and_the_walks_take_the_rest(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when leg 1's phase leaves other than half the share: the first channel's
    leg 1 ends just before half is spent, the second's just after, and the walks go on."""
    src = _added(world, links=_links(DESIGN, LEADERSHIP, RANDOM))
    clock, share = _share_clock(monkeypatch)
    start, ends = clock.t, iter([0.49, 0.51])
    recent: list[str] = []
    walked: list[str] = []

    async def _recent(t: Any, cid: str, phase: PassBudget) -> str:
        recent.append(cid)
        clock.t = start + next(ends) * share
        return "bound"

    async def _walk(t: Any, cid: str) -> str:
        walked.append(cid)
        return "done"

    monkeypatch.setattr(source_sync_slack, "_list_recent", _recent)
    monkeypatch.setattr(source_sync_slack, "_walk", _walk)
    result = _turn(world, src, monkeypatch)
    assert recent == [DESIGN, LEADERSHIP] and walked == [DESIGN, LEADERSHIP, RANDOM]
    assert result.kind_state["slack_channel_cursor"] == RANDOM


def test_the_reply_rounds_stop_with_a_quarter_of_the_share_left(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the rotation's phase leaves other than a quarter of the share: the first
    re-read ends just before three quarters are spent, the second just after."""
    src = _added(world)
    old = world.now[0] - timedelta(days=10)
    for h in range(3):
        at = old + timedelta(hours=h)
        _thread(world, DESIGN, at, [at + timedelta(minutes=5)])
    _turn(world, src, monkeypatch)
    stored = sorted(docs.written())
    assert len(stored) == 3
    world.advance(900)
    clock, share = _share_clock(monkeypatch)
    start, ends = clock.t, iter([0.74, 0.76])
    reread: list[str] = []

    async def _reread(t: Any, d: dict[str, str]) -> str:
        reread.append(d["source_uri"])
        clock.t = start + next(ends) * share
        return "unchanged"

    monkeypatch.setattr(source_sync_slack, "_recheck_thread", _reread)
    result = _turn(world, src, monkeypatch)
    assert reread == stored[:2]
    assert result.kind_state[source_sync_slack.OLDER]["after"] == stored[1]


def test_the_follow_gauge_reads_the_oldest_time_of_each_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from datetime import UTC

    from server.observability import otel_probes

    now = datetime(2026, 12, 15, 12, tzinfo=UTC)
    rows = [
        ("2026-12-14T12:00:00+00:00", "2026-12-15T11:00:00+00:00"),
        ("2026-12-13T12:00:00+00:00", ""),  # a recent round that never finished
        ("", "not a time"),
        ("2026-12-15T00:00:00", "2026-12-15T10:00:00+00:00"),  # a naive time is skipped
    ]
    assert otel_probes._slack_follow_series(rows, now) == [
        (172800.0, {"check": "walk"}),
        (7200.0, {"check": "recent_replies"}),
    ]
    assert otel_probes._slack_follow_series([("", "")], now) == []

    class _Client:
        sql = ""

        def query(self, sql: str) -> Any:
            _Client.sql = sql
            return type("R", (), {"result_rows": rows[:1]})()

    monkeypatch.setattr(otel_probes.settings, "knowledge_source_sync_enabled", True)
    assert otel_probes._probe_slack_follow(_Client(), now) == [
        (86400.0, {"check": "walk"}),
        (3600.0, {"check": "recent_replies"}),
    ]
    assert "source_kind = 'slack'" in _Client.sql and "active" in _Client.sql
    monkeypatch.setattr(otel_probes.settings, "knowledge_source_sync_enabled", False)
    _Client.sql = ""
    assert otel_probes._probe_slack_follow(_Client(), now) == []
    assert _Client.sql == ""


# ---- the rotation and the walk across turns ---------------------------------------------


def _links(*channels: str) -> list[str]:
    return [f"https://acme.slack.com/archives/{c}" for c in channels]


def _walk_listings(world: _World) -> list[httpx.Request]:
    """The history pages a walk read: bounded above, and not a day's re-read."""
    return [
        r
        for r in _requests_of(world, "conversations.history")
        if "latest" in r.url.params and "inclusive" not in r.url.params
    ]


def _entry(result: Any, channel: str = DESIGN) -> dict[str, Any]:
    return result.kind_state["slack_channels"][channel]


def test_leg_1_and_the_walk_go_on_past_a_channel_that_stopped(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when a cursor naming a channel that stopped sends the rotation back to the
    first readable channel, so one that spends every phase keeps the next one waiting."""
    src = _added(world, links=_links(DESIGN, LEADERSHIP, RANDOM))
    world.slack.channel(LEADERSHIP, "leadership", member=False)
    recent: list[str] = []
    walked: list[str] = []

    async def _busy_recent(t: Any, cid: str, phase: PassBudget) -> str:
        recent.append(cid)
        phase.stop_after = phase.started  # the channel spends the whole phase
        return "bound"

    async def _busy_walk(t: Any, cid: str) -> str:
        walked.append(cid)
        t.budget.stop_after = t.budget.started
        return "bound"

    monkeypatch.setattr(source_sync_slack, "_list_recent", _busy_recent)
    monkeypatch.setattr(source_sync_slack, "_walk", _busy_walk)
    _turn(world, src, monkeypatch)
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert recent == [DESIGN, RANDOM] and walked == [DESIGN, RANDOM]


def test_a_walk_resumes_at_day_boundaries_and_writes_each_day_once(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    days = [(world.now[0] - timedelta(days=k)).replace(hour=12) for k in range(4, 14)]
    world.slack.messages[DESIGN] = [_msg(d, f"day {i}") for i, d in enumerate(days)]
    started = slack_domain.iso_second(world.now[0])
    befores = []
    for _ in range(4):
        result = _turn(world, src, monkeypatch, left=3)
        befores.append(_entry(result)["before"])
        world.advance(900)
    # Three documents a turn, newest day first, none twice, no day cut in half.
    assert docs.written() == [_day_uri(DESIGN, d) for d in days]
    assert befores == [_ts(slack_domain.day_start(days[i].date())) for i in (2, 5, 8)] + [""]
    assert _entry(result)["walked_at"] == started
    assert result.kind_state["slack_changes_reflected_at"] == started


def test_a_finished_walk_starts_again_once_the_full_interval_has_passed(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    world.slack.messages[DESIGN] = [_msg(world.now[0] - timedelta(days=5), "old")]
    _turn(world, src, monkeypatch)
    full_s = settings.knowledge_source_sync_full_interval_seconds
    world.advance(full_s - 60)
    _turn(world, src, monkeypatch)
    assert not _walk_listings(world)
    world.advance(60)
    again = _turn(world, src, monkeypatch)
    assert _walk_listings(world)
    assert _entry(again)["walked_at"] == slack_domain.iso_second(world.now[0])
    assert len(docs.items) == 1  # the unchanged day is not written again


def test_a_full_request_restarts_the_walk_and_settles_once_every_readable_walk_followed(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, links=_links(DESIGN, LEADERSHIP))
    world.slack.messages[DESIGN] = [
        _msg(world.now[0] - timedelta(days=4), "four days ago"),
        _msg(world.now[0] - timedelta(days=5), "five days ago"),
    ]
    _turn(world, src, monkeypatch)
    # A stopped channel holds no request.
    world.slack.channel(LEADERSHIP, "leadership", member=False)
    world.slack.messages[DESIGN][1]["text"] = "five days ago, edited"
    world.advance(900)
    asked = world.now[0]
    detail = _detail(world) | {"full": True, "requested_at": asked.isoformat()}
    world.store.states["eng-slack"]["detail"] = json.dumps(detail)
    cut = _turn(world, src, monkeypatch, left=0)
    assert _walk_listings(world) and not cut.complete
    assert _entry(cut)["before"] == _ts(slack_domain.day_start((asked - timedelta(days=4)).date()))
    world.advance(900)
    served = _turn(world, src, monkeypatch)
    walked = slack_domain.aware(_entry(served)["walked_at"])
    assert served.complete and walked is not None and walked >= asked
    assert "five days ago, edited" in docs.items[-1][1].text


def test_a_day_whose_messages_fill_every_page_is_given_up_and_the_walk_finishes(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when one day longer than a listing's pages keeps its walk from finishing,
    so the walk lists the same pages every turn and its served time stops."""
    src = _added(world)
    monkeypatch.setattr(source_sync_slack, "HISTORY_PAGES_PER_CHANNEL", 3)
    world.slack.page_size_history = 2
    busy = (world.now[0] - timedelta(days=5)).replace(hour=12)
    quiet = busy - timedelta(days=1)
    world.slack.messages[DESIGN] = [
        _msg(busy + timedelta(minutes=i), f"message {i}") for i in range(10)
    ] + [_msg(quiet, "the day before")]
    result = _turn(world, src, monkeypatch)
    entry = _entry(result)
    assert entry["walked_at"] and not entry["before"]
    assert result.waits[f"{DESIGN}/day/{busy.date().isoformat()}"][2] == "too_large"
    assert docs.written() == [_day_uri(DESIGN, quiet)]


def _busy(world: _World, cid: str, per_day: int) -> None:
    """`per_day` messages in each of the three days leg 1 lists, from now on back."""
    now = world.now[0]
    world.slack.messages.setdefault(cid, []).extend(
        _msg(now - timedelta(days=d, minutes=m + 1), f"busy {d}/{m}")
        for d in range(3)
        for m in range(per_day)
    )


def _leg_1_pages(world: _World, cid: str) -> list[int]:
    """The place of each history page leg 1 read of `cid` among the turn's requests."""
    return [
        i
        for i, r in enumerate(world.slack.requests)
        if r.url.path.endswith("conversations.history")
        and r.url.params["channel"] == cid
        and "latest" not in r.url.params
    ]


def test_a_busy_channel_s_leg_1_stops_at_its_page_bound_and_the_others_are_listed(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, links=_links(DESIGN, LEADERSHIP, RANDOM))
    world.slack.page_size_history = 5  # 20 pages: 100 messages
    _busy(world, DESIGN, 40)
    for cid in (LEADERSHIP, RANDOM):
        world.slack.messages[cid] = [_msg(world.now[0] - timedelta(minutes=5), "quiet")]
    first = _turn(world, src, monkeypatch)
    pages = _leg_1_pages(world, DESIGN)
    assert len(pages) == source_sync_slack.HISTORY_PAGES_PER_CHANNEL
    assert pages[-1] < min(_leg_1_pages(world, LEADERSHIP) + _leg_1_pages(world, RANDOM))
    assert _entry(first)["since"] == _ts(world.now[0] - timedelta(seconds=60))
    # The day leg 1 did not reach is the daily walk's: each busy day written once.
    busy_days = {_day_uri(DESIGN, world.now[0] - timedelta(days=d, minutes=1)) for d in range(3)}
    assert busy_days <= set(docs.written())
    # Three days without a turn: leg 1, cut again, hands the days below its own to the walk.
    world.advance(3 * 86400)
    _busy(world, DESIGN, 40)
    _turn(world, src, monkeypatch)
    nxt = slack_domain.day_start((world.now[0] - timedelta(seconds=60, days=2)).date())
    assert len(_leg_1_pages(world, DESIGN)) == source_sync_slack.HISTORY_PAGES_PER_CHANNEL
    assert _walk_listings(world)[0].url.params["latest"] == _ts(nxt)
    written = docs.written()
    assert len(written) == len(set(written))  # none twice
    assert {
        _day_uri(c, world.now[0] - timedelta(days=3, minutes=5)) for c in (LEADERSHIP, RANDOM)
    } <= set(written)


# ---- older builds' state, sticky channels, rate limits ----------------------------------


def test_a_channel_entry_an_older_build_wrote_is_read_whole(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    detail = _detail(world)
    read_from = src.items[0]["read_from"]
    detail["slack_channels"] = {DESIGN: {"read_from": read_from, "name": "design", "status": "ok"}}
    world.store.states["eng-slack"]["detail"] = json.dumps(detail)
    old = world.now[0] - timedelta(days=5)
    world.slack.messages[DESIGN] = [_msg(old, "old")]
    result = _turn(world, src, monkeypatch)
    entry = _entry(result)
    assert result.status == "ok" and set(slack_domain.ENTRY_DEFAULTS) <= set(entry)
    assert entry["since"] and entry["walked_at"] and not entry["before"]
    assert docs.written() == [_day_uri(DESIGN, old)]


def test_a_channel_without_the_app_fails_every_turn_and_runs_no_leg(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world, links=_links(DESIGN, LEADERSHIP))
    world.slack.channel(LEADERSHIP, "leadership", member=False)
    world.slack.messages[DESIGN] = [_msg(DAY, "hello")]
    for _ in range(2):
        result = _turn(world, src, monkeypatch)
        assert (result.status, result.error) == ("failed", "not_in_channel: #leadership")
        assert result.complete  # a plain turn's request is settled all the same
        entry = _entry(result, LEADERSHIP)
        assert entry["status"] == "not_in_channel"
        assert not (entry["since"] or entry["walk_started_at"] or entry["walked_at"])
        listed = {r.url.params["channel"] for r in _requests_of(world, "conversations.history")}
        assert listed == {DESIGN} and result.kind_state["slack_channel_cursor"] == LEADERSHIP
        world.advance(900)
    assert docs.written() == [_day_uri(DESIGN, DAY)]


def test_a_rate_limit_in_the_reply_round_keeps_its_place_and_sends_nothing_before_its_time(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    old = world.now[0] - timedelta(days=10)
    ts = _thread(world, DESIGN, old, [old + timedelta(minutes=5)])
    _turn(world, src, monkeypatch)
    world.advance(900)
    world.slack.queue("conversations.replies", httpx.Response(429, headers={"Retry-After": "60"}))
    limited = _turn(world, src, monkeypatch)
    assert limited.status == "rate_limited"
    assert limited.kind_state["next_due_at"] == (world.now[0] + timedelta(seconds=60)).isoformat()
    assert limited.kind_state[source_sync_slack.OLDER]["after"] == ""
    world.advance(30)
    waiting = _turn(world, src, monkeypatch)
    assert waiting.status == "rate_limited" and world.slack.requests == []
    world.advance(31)
    _turn(world, src, monkeypatch)
    assert [r.url.params["ts"] for r in _requests_of(world, "conversations.replies")] == [ts]


# ---- the Postgres authority's owed copies and legal holds -------------------------------


def test_a_private_channel_hands_the_copies_owed_to_clickhouse_and_settles_on_the_heads(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Under the Postgres authority a copy the sync wrote may wait on its delivery to
    ClickHouse: `copies_owed` names it before `every_copy` reads, and the heads decide
    what is still live. Fakes stand for both stores, so no Postgres is needed."""
    src = _added(world)
    ts = _thread(world, DESIGN, DAY, [DAY + timedelta(minutes=5)])
    _turn(world, src, monkeypatch)
    uri = _thread_uri(DESIGN, ts)
    row = docs.rows.pop(uri)  # written, its delivery to ClickHouse still owed
    docs.owed = [uri]
    world.slack.channel(DESIGN, "design", private=True)
    world.advance(900)
    docs.calls.clear()
    second = _turn(world, src, monkeypatch)
    prefix = slack_domain.channel_prefix(TEAM, DESIGN)
    assert docs.calls == ["copies_owed", "every_copy"]
    assert docs.owed_asked == [(prefix, SYNC_WORKER_ACTOR, "", 500)]
    assert docs.removals == [("channel_change", [uri])] and docs.deferred_reads == 0
    assert _entry(second)["removal"] == ""
    # Its tombstone is still owed and ClickHouse lists the copy again: the head is gone.
    docs.rows[uri] = row
    world.advance(900)
    third = _turn(world, src, monkeypatch)
    assert len(docs.removals) == 1 and _entry(third)["removal"] == "done"
    assert not slack_domain.thread_address(TEAM, DESIGN + "1", ts).startswith(prefix)


@pytest.mark.parametrize("unread", ["copies_owed", "head_facts"])
def test_a_private_channel_s_removal_stays_pending_while_a_list_is_unread(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch, unread: str
) -> None:
    src = _added(world)
    ts = _thread(world, DESIGN, DAY, [DAY + timedelta(minutes=5)])
    _turn(world, src, monkeypatch)
    world.slack.channel(DESIGN, "design", private=True)
    if unread == "copies_owed":
        docs.owed_error = RuntimeError("the authority did not answer")
    else:
        docs.heads_error = RuntimeError("the heads did not answer")
    for _ in range(2):
        world.advance(900)
        assert _entry(_turn(world, src, monkeypatch))["removal"] == ""
    # An unread owed list hands ClickHouse's copies; unread heads hand nothing.
    handed = [("channel_change", [_thread_uri(DESIGN, ts)])] if unread == "copies_owed" else []
    assert docs.removals == handed


def _stored_threads(docs: _Docs, n: int) -> list[str]:
    uris = []
    for i in range(n):
        ts = _ts(DAY + timedelta(seconds=i))
        uris.append(_thread_uri(DESIGN, ts))
        docs.put(uris[-1], f"{DESIGN}/{ts}")
    return uris


def test_a_stopped_channel_hands_only_what_no_hold_keeps_and_settles_the_turn_after(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    world.slack.channel(DESIGN, "design", private=True)
    uris = _stored_threads(docs, 1500)
    docs.held = HeldSet({}, {u: (1,) for u in uris[:1200]})
    docs.deferred = set(uris[:1200])  # deferred by earlier turns
    first = _turn(world, src, monkeypatch)
    assert docs.removals == [("channel_change", uris[1200:])] and docs.deferred_reads == 1
    assert _entry(first)["removal"] == ""
    world.advance(900)
    second = _turn(world, src, monkeypatch)
    assert len(docs.removals) == 1 and _entry(second)["removal"] == "done"


def test_a_stopped_channel_hands_its_unheld_documents_first_and_each_held_one_once(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    world.slack.channel(DESIGN, "design", private=True)
    uris = _stored_threads(docs, 4)
    docs.held = HeldSet({}, {u: (1,) for u in uris[:2]})
    _turn(world, src, monkeypatch)
    assert docs.removals == [("channel_change", uris[2:] + uris[:2])]
    world.advance(900)
    second = _turn(world, src, monkeypatch)
    assert len(docs.removals) == 1 and _entry(second)["removal"] == "done"


# ---- moved messages, tombstones, below the floor ----------------------------------------


def _reply_to(world: _World, cid: str, message: dict[str, Any], at: datetime) -> None:
    """A first reply makes `message` a thread parent."""
    message.update(thread_ts=message["ts"], reply_count=1, latest_reply=_ts(at))
    world.slack.threads[(cid, message["ts"])] = [
        message,
        _msg(at, "a reply", BEN, thread_ts=message["ts"]),
    ]


def test_a_day_that_lost_a_message_to_a_thread_waits_then_is_rewritten_and_purged(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    first, moved, last = (
        _msg(DAY + timedelta(minutes=m), text) for m, text in ((0, "one"), (5, "two"), (9, "x"))
    )
    world.slack.messages[DESIGN] = [first, moved, last]
    _turn(world, src, monkeypatch)
    day = _day_uri(DESIGN, DAY)
    _reply_to(world, DESIGN, moved, DAY + timedelta(hours=1))
    world.advance(900)
    waited = _turn(world, src, monkeypatch)
    assert docs.written() == [day, _thread_uri(DESIGN, moved["ts"])] and waited.skipped == 1
    world.advance(3600)
    rewritten = _turn(world, src, monkeypatch)
    assert docs.written()[-1] == day and "two" not in docs.items[-1][1].text
    assert docs.retired == [] and docs.removals == []
    assert rewritten.kind_state["slack_purge_below"][day][0] == 2
    world.advance(3601)
    _turn(world, src, monkeypatch)
    assert docs.purges == [{"uris": [day], "below_revision": {day: 2}, "vectors": "window"}]
    assert all("two" not in text for text in docs.versions[day].values())


def test_a_day_whose_messages_moved_or_were_deleted_is_removed_as_deleted(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    moved, deleted = _msg(DAY, "moved"), _msg(DAY + timedelta(minutes=5), "deleted")
    world.slack.messages[DESIGN] = [moved, deleted]
    _turn(world, src, monkeypatch)
    _reply_to(world, DESIGN, moved, DAY + timedelta(hours=1))
    world.slack.messages[DESIGN].remove(deleted)
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert docs.removals == [("store_deleted", [_day_uri(DESIGN, DAY)])] and docs.retired == []


@pytest.mark.parametrize("unread", ["heads", "maps", "no_map", "held", "queue_full"])
def test_a_moved_day_stays_live_while_its_retirement_is_unsure_or_held(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch, unread: str
) -> None:
    src = _added(world)
    only = _msg(DAY, "lunch?")
    world.slack.messages[DESIGN] = [only]
    _turn(world, src, monkeypatch)
    day = _day_uri(DESIGN, DAY)
    _reply_to(world, DESIGN, only, DAY + timedelta(hours=1))
    if unread == "heads":
        docs.heads_error = RuntimeError("the heads did not answer")
    elif unread == "maps":
        docs.maps_error = RuntimeError("the turn maps did not answer")
    elif unread == "no_map":
        docs.maps.clear()  # written before turn maps were stored
    elif unread == "held":
        docs.held = HeldSet({}, {day: (1,)})
    else:
        detail = _detail(world)
        queued = slack_domain.iso_second(world.now[0])
        detail["slack_purge_whole"] = {f"{day}-{i}": ["d", queued] for i in range(500)}
        world.store.states["eng-slack"]["detail"] = json.dumps(detail)
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert docs.retired == [] and docs.removals == [] and day in docs.rows
    if unread == "held":
        docs.held = held_set_of([])  # the hold released
        world.advance(900)
        released = _turn(world, src, monkeypatch)
        assert docs.retired == [day] and list(released.kind_state["slack_purge_whole"]) == [day]


def test_a_deleted_parent_with_replies_is_rewritten_without_it_under_the_same_title(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    ts = _thread(world, DESIGN, DAY, [DAY + timedelta(minutes=5), DAY + timedelta(minutes=9)])
    _turn(world, src, monkeypatch)
    title = docs.items[-1][0]["name"]
    parent = world.slack.threads[(DESIGN, ts)][0]
    parent.update(subtype="tombstone", user="USLACKBOT", text="This message was deleted.")
    world.advance(900)
    _turn(world, src, monkeypatch)
    f, item, _ = docs.items[-1]
    assert f["name"] == title and item.meta.address == _thread_uri(DESIGN, ts)
    assert "the plan" not in item.text and "reply 1" in item.text
    assert item.metadata["source_message_count"] == 2 and docs.removals == []


def test_a_moved_message_deleted_in_slack_leaves_no_stored_version(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """X is written in its day, moves into a thread, then is deleted: once both purges
    ran, no version of the day or the thread, nor a turn map, holds it."""
    src = _added(world)
    x, other = _msg(DAY, "decide on X"), _msg(DAY + timedelta(minutes=5), "standup")
    world.slack.messages[DESIGN] = [x, other]
    _turn(world, src, monkeypatch)
    _reply_to(world, DESIGN, x, DAY + timedelta(minutes=30))
    world.advance(900)
    _turn(world, src, monkeypatch)  # the thread written, the day waits
    world.advance(3600)
    _turn(world, src, monkeypatch)  # the day rewritten without X
    x.update(subtype="tombstone", user="USLACKBOT", text="This message was deleted.")
    world.advance(900)
    _turn(world, src, monkeypatch)  # the thread rewritten without X
    world.advance(3601)
    _turn(world, src, monkeypatch)
    day, thread = _day_uri(DESIGN, DAY), _thread_uri(DESIGN, x["ts"])
    assert sorted(uri for p in docs.purges for uri in p["uris"]) == sorted([day, thread])
    assert docs.versions[day] and docs.versions[thread]
    assert all("decide on X" not in t for uri in (day, thread) for t in docs.versions[uri].values())
    x_link = slack_domain.permalink("https://acme.slack.com/", DESIGN, x["ts"])
    assert all(turn.permalink != x_link for m in docs.maps.values() for turn in m.turns)


def test_a_moved_only_message_deleted_in_slack_leaves_no_version_of_its_day(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    x = _msg(DAY, "decide on X")
    world.slack.messages[DESIGN] = [x]
    _turn(world, src, monkeypatch)
    day = _day_uri(DESIGN, DAY)
    _reply_to(world, DESIGN, x, DAY + timedelta(minutes=30))
    world.advance(900)
    _turn(world, src, monkeypatch)
    assert docs.retired == [day]
    world.advance(3601)
    _turn(world, src, monkeypatch)
    assert docs.versions[day] == {}  # purged whole: a restore finds no version


def test_after_read_again_the_copies_below_the_new_floor_are_still_followed(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = _added(world)
    then = world.now[0]
    emptied = _msg(then - timedelta(days=4), "soon deleted")
    ts = _thread(world, DESIGN, then - timedelta(days=5), [then - timedelta(days=5, hours=-1)])
    world.slack.messages[DESIGN].append(emptied)
    _turn(world, src, monkeypatch)
    day, thread = _day_uri(DESIGN, then - timedelta(days=4)), _thread_uri(DESIGN, ts)
    assert set(docs.written()) == {day, thread}
    # Sixty days on the channel is read again: its floor is thirty days before now.
    world.advance(60 * 86400)
    again = dataclasses.replace(
        src, items=[{**src.items[0], "read_from": slack_domain.iso_second(world.now[0])}]
    )
    world.slack.messages[DESIGN].remove(emptied)
    parent = world.slack.threads[(DESIGN, ts)][0]
    parent.update(text="the plan, edited", edited={"ts": _ts(world.now[0] - timedelta(hours=1))})
    unread = _thread(world, DESIGN, then - timedelta(days=6), [then - timedelta(days=6, hours=-1)])
    written = len(docs.items)
    _turn(world, again, monkeypatch)
    assert docs.removals == [("store_deleted", [day])]
    assert [item.meta.address for _, item, _ in docs.items[written:]] == [thread]
    assert "the plan, edited" in docs.items[-1][1].text
    assert _thread_uri(DESIGN, unread) not in docs.rows


# ---- the purge queues -------------------------------------------------------------------


def test_the_purge_fake_takes_purge_documents_own_parameters() -> None:
    real = inspect.signature(document_purge.purge_documents).parameters
    fake = inspect.signature(_Docs.purge).parameters
    assert [(n, p.kind) for n, p in real.items()] == [
        (n, p.kind) for n, p in fake.items() if n != "self"
    ]
    assert real["vectors"].kind is inspect.Parameter.KEYWORD_ONLY
    assert real["vectors"].default is inspect.Parameter.empty


def _purging(
    *,
    held: HeldSet | None = None,
    below: dict[str, list[Any]] | None = None,
    whole: dict[str, list[Any]] | None = None,
) -> Any:
    """What the purge leg reads of a turn."""
    start = time.monotonic()
    return SimpleNamespace(
        src=KnowledgeSource("acme", "eng", "eng-slack", "slack", "id-1"),
        ns="eng",
        now=T0,
        held=held or held_set_of([]),
        stopped=False,
        result=source_sync.TurnResult(),
        run=source_sync.Pass(budget=PassBudget(start, start + 60.0), left=10),
        purge_below=below or {},
        purge_whole=whole or {},
    )


def _ago(minutes: float) -> str:
    return (T0 - timedelta(minutes=minutes)).isoformat()


def test_the_purge_queue_waits_until_its_oldest_entry_is_an_hour_old(docs: _Docs) -> None:
    t = _purging(below={"u30": [2, _ago(30)], "u20": [3, _ago(20)], "u10": [4, _ago(10)]})
    asyncio.run(source_sync_slack._purge_queued(t))
    assert docs.purges == []
    t.now = T0 + timedelta(minutes=31)
    asyncio.run(source_sync_slack._purge_queued(t))
    assert docs.purges == [
        {
            "uris": ["u30", "u20", "u10"],
            "below_revision": {"u30": 2, "u20": 3, "u10": 4},
            "vectors": "window",
        }
    ]
    assert t.purge_below == {}


def test_a_full_purge_batch_takes_the_hundred_oldest_and_keeps_what_is_left(
    docs: _Docs,
) -> None:
    t = _purging(below={f"u{i:03d}": [1, _ago(i / 60)] for i in range(150)})
    docs.purge_left = {"u149"}
    asyncio.run(source_sync_slack._purge_queued(t))
    (purge,) = docs.purges
    assert purge["uris"] == [f"u{i:03d}" for i in range(149, 49, -1)]
    assert sorted(t.purge_below) == [f"u{i:03d}" for i in range(50)] + ["u149"]


def test_a_held_entry_leaves_the_older_versions_queue_and_stays_in_the_whole_one(
    docs: _Docs,
) -> None:
    held = HeldSet({}, {"held-rev": (1,), "held-day": (1,)})
    t = _purging(
        held=held,
        below={"held-rev": [2, _ago(120)], "free-rev": [2, _ago(120)]},
        whole={"held-day": ["d1", _ago(120)], "free-day": ["d2", _ago(120)]},
    )
    asyncio.run(source_sync_slack._purge_queued(t))
    assert [p["uris"] for p in docs.purges] == [["free-rev"], ["free-day"]]
    assert t.purge_below == {} and list(t.purge_whole) == ["held-day"]


def test_a_failed_purge_keeps_its_queue_and_a_day_restored_first_leaves_it(
    docs: _Docs,
) -> None:
    t = _purging(below={"u1": [2, _ago(90)]}, whole={"d1": ["doc-1", _ago(90)]})
    docs.purge_error = RuntimeError("the store did not answer")
    asyncio.run(source_sync_slack._purge_queued(t))
    assert list(t.purge_below) == ["u1"] and list(t.purge_whole) == ["d1"]
    docs.purge_error = None
    docs.purge_unremoved = {"d1"}
    asyncio.run(source_sync_slack._purge_queued(t))
    assert t.purge_below == {} and t.purge_whole == {}


def test_a_rewrite_raises_the_queued_revision_and_keeps_its_first_time(docs: _Docs) -> None:
    uri = _thread_uri(DESIGN, "1765627200.000100")
    t = _purging()
    docs.heads[uri] = document_state.HeadFacts(0, False, None, "-", "d1", 2, {}, ())
    asyncio.run(source_sync_slack._queue_purge(t, uri))
    docs.heads[uri] = docs.heads[uri]._replace(revision=3)
    t.now = T0 + timedelta(minutes=20)
    asyncio.run(source_sync_slack._queue_purge(t, uri))
    assert t.purge_below == {uri: [3, T0.isoformat()]}
    docs.heads_error = RuntimeError("the heads did not answer")
    other = _thread_uri(DESIGN, "1765627300.000100")
    asyncio.run(source_sync_slack._queue_purge(t, other))
    assert other not in t.purge_below
