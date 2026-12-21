"""Speaker erasure on a Slack thread: the suppressor every discussion write applies
(`suppression.Suppressor`, inside `discussion_writes.write_item`) finds a person by Slack
member ID or email through the thread's turn map, replaces their messages with the
placeholder, records one `speaker.suppressed` row per write, keeps them under a legal hold
with a wait row, and never retitles a chat. The Slack turn has no suppressor call of its
own, and its reply rotation does not rewrite a thread the suppressor changed."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from server.erasure.domain import scopes
from server.erasure.domain import speaker_match as sm
from server.knowledge.app import (
    discussion_writes,
    source_gate,
    source_sync,
    source_sync_slack,
    suppression,
)
from server.knowledge.app.removal_audit import address_sha256
from server.knowledge.domain import slack
from server.knowledge.domain.discussion import DiscussionItem, ItemMeta, TurnMap
from server.knowledge.domain.legal_holds import HeldSet
from server.knowledge.domain.slack import Person
from server.knowledge.domain.source_controls import Controls
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.domain.speaker_text import PLACEHOLDER
from tests.unit.test_knowledge_source_slack import DESIGN, _added, _turn, _World
from tests.unit.test_knowledge_source_slack import fake as fake  # the fixtures
from tests.unit.test_knowledge_source_slack import world as world
from tests.unit.test_knowledge_source_sync_slack import ANA as SYNC_ANA
from tests.unit.test_knowledge_source_sync_slack import _Docs, _requests_of
from tests.unit.test_knowledge_source_sync_slack import _thread as _listed_thread
from tests.unit.test_knowledge_source_sync_slack import docs as docs

# The real write, kept before the turn harness's `docs` fixture replaces it.
WRITE_ITEM = discussion_writes.write_item
SRC = KnowledgeSource(org="acme", namespace="eng", name="eng-slack", kind="slack", source_id="s1")

ORG = "acme"
CID = "C0123ABCD"
AT = datetime(2026, 12, 3, 14, 2, tzinfo=UTC)
ANA, BEN = "U0123ABCD", "U0123ABCE"
PEOPLE = {ANA: Person(ANA, "Ana Lima", "ana@example.com"), BEN: Person(BEN, "Ben Ode")}


def _person(**identifiers: list[str]) -> sm.HashedPerson:
    request = {"namespaces": ["eng"], "identifiers": identifiers}
    stored = scopes.hash_speaker_scope(
        ORG,
        scopes.parse_speaker_scope(json.dumps(request)),
        preview_sha256="",
        narrowed={},
        decisions_reach="scope",
    )
    return sm.HashedPerson.of_scope(ORG, scopes.parse_speaker_scope(stored))


def _suppressor(person: sm.HashedPerson) -> suppression.Suppressor:
    entry = sm.SuppressionEntry(
        entry_id="sx_1",
        erasure_id="er_1",
        reference="T-1",
        person=person,
        retitle_later=True,
        retitled=frozenset(),
        selected={},
        kept_titles=frozenset(),
        decision_reach=("eng",),
        include_naming_decisions=False,
        state="active",
    )
    return suppression.Suppressor.of(ORG, [entry])


def _msg(at: datetime, text: str, user: str, **kw: Any) -> dict[str, Any]:
    return {"type": "message", "ts": slack.ts_of(at), "user": user, "text": text, **kw}


def _thread() -> DiscussionItem:
    ts = slack.ts_of(AT)
    rendered = slack.render(
        [
            _msg(AT, "Ana Lima thinks we ship on Friday", ANA, thread_ts=ts),
            _msg(AT + timedelta(minutes=5), "Agreed", BEN, thread_ts=ts),
            _msg(AT + timedelta(minutes=9), "Done", ANA, thread_ts=ts),
        ],
        item_type="slack_thread",
        channel_id=CID,
        channel_name="design",
        team_url="https://acme.slack.com/",
        thread_ts=ts,
        people=PEOPLE,
    )
    assert rendered is not None
    address = slack.thread_address("T0123ABCD", CID, ts)
    title = "#design · thread started 14:02 UTC · 3 Dec 2026"
    meta = slack.rendered_meta(
        rendered,
        item_id=f"{CID}/{ts}",
        address=address,
        title=title,
        channel_id=CID,
        channel_name="design",
        thread_ts=ts,
    )
    return DiscussionItem(meta, title, rendered.text, rendered.turn_map, {"source_kind": "slack"})


def test_a_member_id_or_an_email_replaces_the_persons_messages_and_keeps_the_title() -> None:
    item = _thread()
    for person in (_person(slack_user_ids=[ANA]), _person(emails=["ana@example.com"])):
        r = _suppressor(person).apply(item, held=False)
        assert (r.dropped, r.kept_for_holds, r.entries) == (2, 0, ("sx_1",))
        assert r.item.text.count(PLACEHOLDER) == 2
        assert "ship on Friday" not in r.item.text and "Done" not in r.item.text
        assert "Ben Ode (14:07 UTC): Agreed" in r.item.text
        assert [p.store_id for p in r.item.turn_map.participants] == [BEN]
        # A chat keeps its channel's title, even with retitle_later.
        assert r.item.title == item.title


def test_a_held_thread_is_written_whole_and_counts_the_kept_messages() -> None:
    item = _thread()
    r = _suppressor(_person(slack_user_ids=[ANA])).apply(item, held=True)
    assert r.item is item
    assert (r.dropped, r.kept_for_holds) == (0, 2)


def test_another_member_is_not_matched() -> None:
    item = _thread()
    r = _suppressor(_person(slack_user_ids=["U0999ZZZZ"])).apply(item, held=False)
    assert r.item is item and r.entries == ()


def test_the_slack_turn_has_no_suppressor_call_of_its_own() -> None:
    """The suppressor runs inside `write_item`; the turn hashes the rendering before it, so
    a re-check of a suppressed thread finds it unchanged and never writes erased words."""
    text = Path(source_sync_slack.__file__).read_text(encoding="utf-8")
    assert "suppression." not in text and "Suppressor" not in text and ".apply(" not in text


# ---- through `write_item` -------------------------------------------------------------


class _Writes:
    """What `write_item` did with a Slack thread: the text it stored, the hold reads, the
    `speaker.suppressed` rows and the wait rows."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, holds: tuple[int, ...] = ()) -> None:
        from server.erasure.app import hold_waits
        from server.knowledge.app import legal_holds
        from server.observability import audit

        self.stored: list[str] = []
        self.hold_reads: list[str] = []
        self.audits: list[tuple[str, list[dict[str, Any]]]] = []
        self.waits: list[dict[str, Any]] = []

        async def write_document(src: Any, f: Any, uri: str, content: str, **kw: Any) -> bool:
            self.stored.append(content)
            return True

        async def held_documents(
            org: str, ns: str, uris: list[str], *, held: Any = None
        ) -> dict[str, tuple[int, ...]]:
            self.hold_reads.extend(uris)
            return {u: holds for u in uris} if holds else {}

        async def emit_many(event: str, *, subjects: Any, **kw: Any) -> None:
            self.audits.append((event, list(subjects)))

        async def record_waits(org: str, ns: str, *a: Any, **kw: Any) -> int:
            self.waits.append(kw)
            return 1

        monkeypatch.setattr(source_sync, "write_document", write_document)
        monkeypatch.setattr(legal_holds, "held_documents", held_documents)
        monkeypatch.setattr(audit, "emit_many", emit_many)
        monkeypatch.setattr(hold_waits, "record_waits", record_waits)


def _write(person: sm.HashedPerson, holds: dict[str, tuple[int, ...]]) -> DiscussionItem:
    """`_thread()` written by `write_item` under a turn's gate holding the person's entry
    and the namespace's holds."""
    item = _thread()
    gate = source_gate.Gate(
        SRC,
        Controls(SRC.source_id, 0, "all"),
        HeldSet({}, holds),
        AT,
        kept_before={},
        known={},
        suppressor=_suppressor(person),
    )

    async def go() -> None:
        with source_gate.bound(gate):
            assert await WRITE_ITEM(
                SRC, {"id": "x", "modifiedTime": "t"}, item, ingested_format="slack"
            )

    asyncio.run(go())
    return item


@pytest.mark.parametrize(
    "person",
    [{"slack_user_ids": [ANA]}, {"emails": ["ana@example.com"]}],
    ids=["slack_id", "email"],
)
def test_a_slack_write_replaces_the_persons_messages_and_records_one_row(
    monkeypatch: pytest.MonkeyPatch, person: dict[str, list[str]]
) -> None:
    w = _Writes(monkeypatch)
    item = _write(_person(**person), {})
    [text] = w.stored
    assert text.count(PLACEHOLDER) == 2 and "ship on Friday" not in text
    [(event, [row])] = w.audits
    assert event == suppression.SUPPRESSED_EVENT
    assert row["entry_id"] == "sx_1" and row["turns"] == 2
    assert row["address_sha256"] == address_sha256(item.meta.address)
    assert w.waits == [] and w.hold_reads == []


def test_a_held_slack_write_keeps_the_persons_messages_and_records_a_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = _Writes(monkeypatch, holds=(4,))
    item = _write(_person(slack_user_ids=[ANA]), {"other://doc": (9,)})
    [text] = w.stored
    assert "ship on Friday" in text and PLACEHOLDER not in text  # a hold wins
    assert w.hold_reads == [item.meta.address] and w.audits == []
    [wait] = w.waits
    assert wait["suppression_entry"] == "sx_1" and wait["turns"] == {item.meta.address: 2}


def test_the_rotation_does_not_rewrite_a_thread_the_suppressor_changed(
    world: _World, docs: _Docs, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails when the turn hashes what the suppressor stored rather than its own
    rendering: every re-read would then find the thread changed and write it again."""
    src = _added(world, backfill_days=60)
    world.suppressor = _suppressor(_person(slack_user_ids=[SYNC_ANA]))
    w = _Writes(monkeypatch)

    async def write_document(
        src: Any,
        f: Any,
        uri: str,
        content: str,
        *,
        turn_map: TurnMap,
        item_meta: ItemMeta,
        extra_metadata: dict[str, Any] | None,
        **kw: Any,
    ) -> bool:
        """The store as the turn's fakes read it back."""
        item = DiscussionItem(item_meta, f["name"], content, turn_map, extra_metadata or {})
        return await docs.write_item(src, f, item, **kw)

    monkeypatch.setattr(source_sync_slack.discussion_writes, "write_item", WRITE_ITEM)
    monkeypatch.setattr(source_sync, "write_document", write_document)
    start = world.now[0] - timedelta(days=20)
    ts = _listed_thread(world, DESIGN, start, [start + timedelta(hours=1)])
    _turn(world, src, monkeypatch)
    ((_, item, _),) = docs.items
    assert PLACEHOLDER in item.text and "the plan" not in item.text
    assert len(w.audits) == 1
    world.slack.messages[DESIGN] = []  # only the rotation reads it now
    world.advance(900)
    _turn(world, src, monkeypatch)
    replies = [r.url.params["ts"] for r in _requests_of(world, "conversations.replies")]
    assert replies == [ts] and len(docs.items) == 1
