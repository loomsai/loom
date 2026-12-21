"""`discussion_writes`: the one sync-path write of a meeting or chat item, a turn map
recorded after its row and never failing it, the head's map carried over a write of its
own text, and the speaker suppression each write applies: gated or not, held, and for a
mirrored source."""

from __future__ import annotations

import asyncio
import dataclasses
import json
import logging
from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.app import discussion_writes, private_sync, source_sync
from server.knowledge.domain import access_list
from server.knowledge.domain.discussion import DiscussionItem, ItemMeta, TurnMap
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store.documents import DocumentRow

WHEN = datetime(2026, 11, 3, 14, 0, tzinfo=UTC)
SRC = KnowledgeSource(
    org="acme", namespace="meetings", name="calls", kind="recording", source_id="s1"
)
F = {"id": "rec1", "name": "listed name", "modifiedTime": "2026-11-03T15:00:00.123Z", "uri": "u"}


def _map(topic: str = "Weekly") -> TurnMap:
    return TurnMap(
        "meeting", "meeting_transcript", WHEN, "turn", WHEN, "", topic, (), (), (), False, 1
    )


def _item(
    *, when: datetime | None = WHEN, metadata: dict[str, Any] | None = None
) -> DiscussionItem:
    meta = ItemMeta("rec1", "zoom://m/1", "meeting_transcript", when, "Weekly")
    return DiscussionItem(meta, "Weekly sync", "Ana: hi", _map(), metadata or {})


def _doc(**over: Any) -> DocumentRow:
    fields: dict[str, Any] = {
        "org": "acme",
        "namespace": "meetings",
        "source_uri": "zoom://m/1",
        "doc_id": "d1",
        "content": "Ana: hi",
        "version": 1,
        "revision": 3,
        "ingested_at": WHEN,
        "metadata": json.dumps({"ingested_format": "transcript"}),
    }
    return DocumentRow(**(fields | over))


@pytest.fixture
def written(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    async def write_document(src: Any, f: Any, uri: str, content: str, **kw: Any) -> bool:
        calls.append({"src": src, "f": f, "uri": uri, "content": content, **kw})
        return bool(kw.get("extra_metadata") is None or not kw["extra_metadata"].get("refuse"))

    monkeypatch.setattr(source_sync, "write_document", write_document)
    return calls


async def test_write_item_hands_the_item_and_its_map_to_write_document(
    written: list[dict[str, Any]],
) -> None:
    assert await discussion_writes.write_item(SRC, F, _item(), ingested_format="transcript")
    (call,) = written
    stamps = {"createdTime": "", "author": "", "item_type": "meeting_transcript"}
    assert call["f"] == {**F, "name": "Weekly sync", **stamps}
    assert call["f"]["modifiedTime"] == F["modifiedTime"]  # the revision key, byte for byte
    assert (call["uri"], call["content"]) == ("zoom://m/1", "Ana: hi")
    assert call["turn_map"] == _map()
    assert call["source_date"] == WHEN.isoformat()
    assert call["extra_metadata"] is None
    assert call["permissions"] == access_list.UNREAD
    assert call["ingested_format"] == "transcript"
    # The write-time rule recheck judges what the item said of itself.
    assert call["item_meta"] == _item().meta
    # The suppressor the item applied, so its content test reads no entries again.
    assert call["suppressor"].org == "acme" and call["suppressor"].entries == ()


async def test_a_meeting_is_created_at_its_start_unless_the_listing_says(
    written: list[dict[str, Any]],
) -> None:
    starts = datetime(2026, 11, 3, 13, 0, tzinfo=UTC)
    meta = ItemMeta("rec1", "zoom://m/1", "meeting_transcript", WHEN, "Weekly", starts_at=starts)
    item = DiscussionItem(meta, "Weekly sync", "Ana: hi", _map(), {})
    await discussion_writes.write_item(SRC, F, item, ingested_format="transcript")
    listed = {**F, "createdTime": "2026-11-03T12:59:00Z"}
    await discussion_writes.write_item(SRC, listed, item, ingested_format="transcript")
    first, second = written
    assert first["f"]["createdTime"] == starts.isoformat()
    assert second["f"]["createdTime"] == "2026-11-03T12:59:00Z"


async def test_write_item_without_an_item_time_keeps_the_listing_date(
    written: list[dict[str, Any]],
) -> None:
    mirror = access_list.AccessList(owner="human:ana")
    item = _item(when=None, metadata={"text_sha256": "abc"})
    await discussion_writes.write_item(
        SRC, F, item, ingested_format="transcript", permissions=mirror
    )
    (call,) = written
    assert call["source_date"] is None
    assert call["extra_metadata"] == {"text_sha256": "abc"}
    assert call["permissions"] == mirror


async def test_write_item_answers_false_and_raises_as_write_document_does(
    written: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    refused = _item(metadata={"refuse": True})
    assert (
        await discussion_writes.write_item(SRC, F, refused, ingested_format="transcript") is False
    )

    async def fails(*args: Any, **kw: Any) -> bool:
        raise RuntimeError("the store failed")

    monkeypatch.setattr(source_sync, "write_document", fails)
    with pytest.raises(RuntimeError, match="the store failed"):
        await discussion_writes.write_item(SRC, F, _item(), ingested_format="transcript")


@pytest.fixture
def ticks(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    seen: list[tuple[str, int]] = []
    monkeypatch.setattr(
        discussion_writes,
        "record_turn_map_write",
        lambda *, outcome, n=1: seen.append((outcome, n)),
    )
    return seen


async def test_a_map_is_written_at_its_rows_key_and_counted(
    ticks: list[tuple[str, int]], monkeypatch: pytest.MonkeyPatch
) -> None:
    inserted: list[Any] = []

    async def write(items: Any, **_: Any) -> None:
        inserted.append(list(items))

    monkeypatch.setattr(discussion_writes.discussion_turns, "write_turn_maps", write)
    assert await discussion_writes.record_turn_map(_doc(), _map())
    assert await discussion_writes.record_turn_map(_doc(), None) is False
    assert await discussion_writes.record_turn_maps([(_doc(), _map()), (_doc(revision=4), _map())])
    assert await discussion_writes.record_turn_maps([]) is False
    assert [[(d.revision, tm) for d, tm in call] for call in inserted] == [
        [(3, _map())],
        [(3, _map()), (4, _map())],
    ]
    assert ticks == [("written", 1), ("written", 2)]


async def test_a_failed_map_is_deferred_and_never_fails_the_write(
    ticks: list[tuple[str, int]], monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    async def fails(items: Any, **_: Any) -> None:
        raise RuntimeError("ClickHouse is down")

    monkeypatch.setattr(discussion_writes.discussion_turns, "write_turn_maps", fails)
    with caplog.at_level(logging.WARNING):
        assert await discussion_writes.record_turn_map(_doc(), _map()) is False
        assert await discussion_writes.record_turn_maps([(_doc(), _map())]) is False
    assert ticks == [("deferred", 1), ("deferred", 1)]
    assert "turn map deferred for acme/meetings/zoom://m/1" in caplog.text
    with pytest.raises(RuntimeError):
        await discussion_writes.record_turn_map(_doc(), _map(), strict=True)


async def test_private_work_ticks_no_counter_and_logs_no_deferred_map(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    from server.observability import metrics

    seen: list[tuple[int, str]] = []

    class _Counter:
        def add(self, n: int, attributes: Any) -> None:
            seen.append((n, attributes["outcome"]))

    async def write(items: Any, **_: Any) -> None:
        return None

    async def fails(items: Any, **_: Any) -> None:
        raise RuntimeError("ClickHouse is down")

    async def written_then_deferred() -> None:
        monkeypatch.setattr(discussion_writes.discussion_turns, "write_turn_maps", write)
        await discussion_writes.record_turn_map(_doc(), _map())
        monkeypatch.setattr(discussion_writes.discussion_turns, "write_turn_maps", fails)
        await discussion_writes.record_turn_map(_doc(), _map())

    def deferred_records() -> list[str]:
        return [r.getMessage() for r in caplog.records if "turn map deferred" in r.getMessage()]

    monkeypatch.setattr(metrics, "_turn_map_writes", _Counter())
    with caplog.at_level(logging.WARNING):
        with private_sync.scope():
            await written_then_deferred()
        assert (seen, deferred_records()) == ([], [])
        await written_then_deferred()
    assert seen == [(1, "written"), (1, "deferred")]
    (record,) = deferred_records()
    assert record.startswith("turn map deferred for acme/meetings/zoom://m/1: ")


@pytest.fixture
def stored_maps(monkeypatch: pytest.MonkeyPatch) -> list[list[Any]]:
    reads: list[list[Any]] = []

    async def turn_maps_many(org: str, keys: Any, **_: Any) -> dict[Any, TurnMap]:
        reads.append(list(keys))
        return {k: _map(topic=k[1]) for k in keys if k[1] != "zoom://no-map"}

    monkeypatch.setattr(discussion_writes.discussion_turns, "turn_maps_many", turn_maps_many)
    return reads


TRANSCRIPT = {"ingested_format": "transcript"}


async def test_the_heads_map_is_carried_over_its_own_text(stored_maps: list[list[Any]]) -> None:
    head = _doc()
    assert await discussion_writes.carried_maps([(head, "Ana: hi", TRANSCRIPT)]) == {
        "zoom://m/1": _map("zoom://m/1")
    }
    assert stored_maps == [[("meetings", "zoom://m/1", 3)]]


async def test_nothing_is_carried_over_other_text_kind_or_document(
    stored_maps: list[list[Any]],
) -> None:
    head = _doc()
    plain = _doc(metadata="{}")
    writes = [
        (head, "Ana: hi!", TRANSCRIPT),  # changed
        (head, "Ana: hi", {"source_kind": "slack"}),  # a chat over a meeting
        (plain, "Ana: hi", {}),  # no discussion
        (None, "Ana: hi", TRANSCRIPT),  # a new address
    ]
    assert await discussion_writes.carried_maps(writes) == {}
    assert stored_maps == []
    no_map = _doc(source_uri="zoom://no-map")
    assert await discussion_writes.carried_maps([(no_map, "Ana: hi", TRANSCRIPT)]) == {}


async def test_one_read_carries_several_maps(stored_maps: list[list[Any]]) -> None:
    heads = [_doc(source_uri=f"zoom://m/{i}") for i in range(3)]
    carried = await discussion_writes.carried_maps([(h, h.content, TRANSCRIPT) for h in heads])
    assert sorted(carried) == ["zoom://m/0", "zoom://m/1", "zoom://m/2"]
    assert len(stored_maps) == 1 and len(stored_maps[0]) == 3


async def test_one_write_carries_its_heads_map_and_reads_only_for_its_own_text_and_kind(
    stored_maps: list[list[Any]],
) -> None:
    head = _doc()
    assert await discussion_writes.carried_map(head, "Ana: hi", TRANSCRIPT) == _map("zoom://m/1")
    assert stored_maps == [[("meetings", "zoom://m/1", 3)]]
    assert await discussion_writes.carried_map(head, "Ana: hi!", TRANSCRIPT) is None
    assert await discussion_writes.carried_map(head, "Ana: hi", {}) is None
    assert await discussion_writes.carried_map(None, "Ana: hi", TRANSCRIPT) is None
    assert len(stored_maps) == 1


# ---- the speaker suppression a sync write applies ----


class Suppressed:
    """One entry keeping Ana out of `sw.NS`, and what a write did with it: the text it
    stored, the hold reads, the audit rows and the wait rows."""

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        holds: tuple[int, ...] = (),
        sources: dict[str, tuple[int, ...]] | None = None,
    ) -> None:
        from server.erasure.app import hold_waits, speaker_entries
        from server.knowledge.app import legal_holds
        from server.knowledge.domain.legal_holds import HeldSet
        from server.observability import audit
        from tests.unit import speaker_world as sw

        self.entry = sw.entry_of(sw.stored(sw.request()))
        self.stored: list[str] = []
        self.authors: list[str] = []  # each write's `author`, after the suppression
        self.held_sets: list[str] = []
        self.hold_reads: list[str] = []
        self.hold_namespaces: list[str] = []
        self.audits: list[tuple[str, list[dict[str, Any]]]] = []
        self.waits: list[tuple[str, dict[str, Any]]] = []
        self.entry_reads = 0

        async def active_entries(org: str, ns: str) -> tuple[Any, ...]:
            self.entry_reads += 1
            return (self.entry,)

        async def write_document(src: Any, f: Any, uri: str, content: str, **kw: Any) -> bool:
            self.stored.append(content)
            self.authors.append(str(f.get("author") or ""))
            return True

        async def held_set(org: str, ns: str) -> HeldSet:
            self.held_sets.append(ns)
            return HeldSet(sources or {}, {})

        async def held_documents(
            org: str, ns: str, uris: list[str], *, held: Any = None
        ) -> dict[str, tuple[int, ...]]:
            self.hold_reads.extend(uris)
            self.hold_namespaces.append(ns)
            return {u: holds for u in uris} if holds else {}

        async def emit_many(event: str, *, namespace: str, subjects: Any, **kw: Any) -> None:
            self.audits.append((namespace, list(subjects)))

        async def record_waits(org: str, ns: str, *a: Any, **kw: Any) -> int:
            self.waits.append((ns, kw))
            return 1

        monkeypatch.setattr(speaker_entries, "active_entries", active_entries)
        monkeypatch.setattr(source_sync, "write_document", write_document)
        monkeypatch.setattr(legal_holds, "held_set", held_set)
        monkeypatch.setattr(legal_holds, "held_documents", held_documents)
        monkeypatch.setattr(audit, "emit_many", emit_many)
        monkeypatch.setattr(hold_waits, "record_waits", record_waits)


def _ana_item() -> DiscussionItem:
    from tests.unit import speaker_world as sw

    d = sw.meeting("zoom://m/1", [("Ana Ruiz", sw.SHIP), ("Ben Ode", sw.DEMO)])
    meta = ItemMeta("rec1", d.source_uri, d.item_type, d.item_time, d.row.title)
    return DiscussionItem(meta, d.row.title, d.text, d.turn_map, {})


SPEAKER_SRC = KnowledgeSource(
    org="o", namespace="eng", name="calls", kind="recording", source_id="s1"
)
MIRRORED_SRC = KnowledgeSource(
    org="o",
    namespace="eng",
    name="calls",
    kind="recording",
    source_id="s1",
    access="mirrored",
    mirror="m-ana",
)


def _gate(src: KnowledgeSource, entry: Any, holds: dict[str, tuple[int, ...]]) -> Any:
    """A turn's gate: its suppressor read at turn start, and the namespace's holds."""
    from server.knowledge.app import source_gate, suppression
    from server.knowledge.domain.legal_holds import HeldSet
    from server.knowledge.domain.source_controls import Controls

    return source_gate.Gate(
        src,
        Controls(src.source_id, 0, "all"),
        HeldSet({}, holds),
        WHEN,
        kept_before={},
        known={},
        suppressor=suppression.Suppressor.of(src.org, [entry]),
    )


async def test_an_ungated_write_drops_the_persons_turns_and_audits_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit import speaker_world as sw

    s = Suppressed(monkeypatch)
    assert await discussion_writes.write_item(
        SPEAKER_SRC, {**F, "author": "Ana Ruiz"}, _ana_item(), ingested_format="transcript"
    )
    [text] = s.stored
    assert sw.SHIP not in text and sw.DEMO in text
    # The person the suppression took out of the text leaves the author too.
    assert s.authors == [""]
    [(namespace, [subject])] = s.audits
    assert namespace == "eng" and subject["entry_id"] == s.entry.entry_id
    assert subject["turns"] == 1
    assert s.held_sets == ["eng"] and s.hold_reads == [] and s.waits == []


async def test_an_ungated_turn_reads_each_sources_suppressor_and_holds_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    s = Suppressed(monkeypatch)
    with discussion_writes.turn_reads():
        for _ in range(3):
            await discussion_writes.write_item(
                SPEAKER_SRC, F, _ana_item(), ingested_format="transcript"
            )
    assert s.entry_reads == 1 and s.held_sets == ["eng"] and len(s.stored) == 3
    # The turn's reads end with it: the source's next turn reads the entries again.
    with discussion_writes.turn_reads():
        await discussion_writes.write_item(
            SPEAKER_SRC, F, _ana_item(), ingested_format="transcript"
        )
    assert s.entry_reads == 2 and s.held_sets == ["eng", "eng"]


async def test_writes_a_turn_runs_at_once_read_the_suppressor_and_holds_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the writes a turn runs at once (a worker copy turn's visits) each read
    the keep-out list or the held set while the first read is still in flight."""
    from server.erasure.app import speaker_entries
    from server.knowledge.app import legal_holds

    s = Suppressed(monkeypatch)
    entries, held_set = speaker_entries.active_entries, legal_holds.held_set

    async def slow_entries(org: str, ns: str) -> Any:
        await asyncio.sleep(0)  # the other writes start while this read is in flight
        return await entries(org, ns)

    async def slow_held_set(org: str, ns: str) -> Any:
        await asyncio.sleep(0)
        return await held_set(org, ns)

    monkeypatch.setattr(speaker_entries, "active_entries", slow_entries)
    monkeypatch.setattr(legal_holds, "held_set", slow_held_set)
    with discussion_writes.turn_reads():
        await asyncio.gather(
            *(
                discussion_writes.write_item(
                    SPEAKER_SRC, F, _ana_item(), ingested_format="transcript"
                )
                for _ in range(3)
            )
        )
    assert s.entry_reads == 1 and s.held_sets == ["eng"] and len(s.stored) == 3


async def test_a_gated_write_uses_the_turns_suppressor_and_reads_no_hold_without_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import source_gate
    from tests.unit import speaker_world as sw

    s = Suppressed(monkeypatch)
    with source_gate.bound(_gate(SPEAKER_SRC, s.entry, {})):
        await discussion_writes.write_item(
            SPEAKER_SRC, F, _ana_item(), ingested_format="transcript"
        )
    assert s.entry_reads == 0  # read once by open_gate, not per item
    assert sw.SHIP not in s.stored[0]
    assert s.hold_reads == []


async def test_a_held_write_stores_the_persons_turns_and_writes_a_wait_row(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import source_gate
    from tests.unit import speaker_world as sw

    s = Suppressed(monkeypatch, holds=(4,))
    with source_gate.bound(_gate(SPEAKER_SRC, s.entry, {"other://doc": (9,)})):
        await discussion_writes.write_item(
            SPEAKER_SRC, {**F, "author": "Ana Ruiz"}, _ana_item(), ingested_format="transcript"
        )
    assert sw.SHIP in s.stored[0]  # a hold wins
    assert s.authors == ["Ana Ruiz"]
    assert s.hold_reads == ["zoom://m/1"]
    [(namespace, wait)] = s.waits
    assert namespace == "eng" and wait["suppression_entry"] == s.entry.entry_id
    assert wait["turns"] == {"zoom://m/1": 1} and wait["reopen_done"] is True
    assert s.audits == []  # nothing dropped


async def test_a_mirrored_write_under_its_sources_hold_keeps_the_turns_and_waits_in_the_mirror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A mirrored source's turn opens no gate, and its document lives in its mirror,
    whose held set is its namespace's source targets: a hold on the source keeps the
    person's turns, and the wait row lands where the document is stored."""
    from tests.unit import speaker_world as sw

    s = Suppressed(monkeypatch, sources={"calls": (4,)})
    await discussion_writes.write_item(MIRRORED_SRC, F, _ana_item(), ingested_format="transcript")
    assert sw.SHIP in s.stored[0]  # the hold on its source wins
    assert s.held_sets == ["m-ana"] and s.hold_namespaces == ["m-ana"]
    [(namespace, wait)] = s.waits
    assert namespace == "m-ana" and wait["turns"] == {"zoom://m/1": 1}
    assert s.audits == []


async def test_a_mirrored_write_no_hold_covers_is_suppressed_and_audited_under_its_mirror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit import speaker_world as sw

    s = Suppressed(monkeypatch, sources={"other": (9,)})
    await discussion_writes.write_item(MIRRORED_SRC, F, _ana_item(), ingested_format="transcript")
    assert sw.SHIP not in s.stored[0]
    assert s.held_sets == ["m-ana"] and s.waits == []
    [(namespace, _subjects)] = s.audits
    assert namespace == "m-ana"


async def test_unread_holds_fail_a_mirrored_write_that_drops_a_turn(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from server.knowledge.app import legal_holds
    from server.knowledge.domain.legal_holds import HoldsUnreadable

    s = Suppressed(monkeypatch)

    async def unread(org: str, ns: str) -> Any:
        raise HoldsUnreadable("down")

    monkeypatch.setattr(legal_holds, "held_set", unread)
    with pytest.raises(HoldsUnreadable):
        await discussion_writes.write_item(
            MIRRORED_SRC, F, _ana_item(), ingested_format="transcript"
        )
    assert s.stored == [] and s.audits == []


class OptOuts:
    """The attribution opt-out list of every namespace: Ana on it, or a read that fails;
    each read counted."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, *, unreadable: bool = False) -> None:
        from server.knowledge.app import attribution_optout
        from server.knowledge.domain.attribution_optout import OptOut, entry_of
        from tests.unit import speaker_world as sw

        self.reads = 0
        listed = OptOut("o", (entry_of("o", f"Ana Ruiz <{sw.EMAIL}>", actor="", at=WHEN),))

        async def read(org: str, ns: str) -> OptOut:
            self.reads += 1
            if unreadable:
                raise attribution_optout.OptOutUnreadable("RuntimeError")
            return listed

        monkeypatch.setattr(attribution_optout, "read", read)


async def test_a_meeting_write_reads_a_listed_person_as_participant(
    monkeypatch: pytest.MonkeyPatch, written: list[dict[str, Any]]
) -> None:
    from tests.unit import speaker_world as sw

    lists = OptOuts(monkeypatch)
    f = {**F, "author": "Ana Ruiz"}
    assert await discussion_writes.write_item(
        SPEAKER_SRC, f, _ana_item(), ingested_format="transcript"
    )
    [call] = written
    assert call["content"] == f"Participant: {sw.SHIP}\n\nBen Ode: {sw.DEMO}"
    assert call["turn_map"].participants == (sw.BEN,)
    assert call["f"]["author"] == "" and lists.reads == 1


async def test_an_erased_persons_turns_go_before_the_opt_out_relabels_any(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from tests.unit import speaker_world as sw

    s = Suppressed(monkeypatch)
    OptOuts(monkeypatch)
    await discussion_writes.write_item(SPEAKER_SRC, F, _ana_item(), ingested_format="transcript")
    [text] = s.stored
    assert sw.SHIP not in text and "Participant" not in text and sw.DEMO in text


async def test_an_unreadable_list_stores_nothing_and_is_read_once_a_turn(
    monkeypatch: pytest.MonkeyPatch, written: list[dict[str, Any]]
) -> None:
    from server.knowledge.app import attribution_optout

    lists = OptOuts(monkeypatch, unreadable=True)
    with discussion_writes.turn_reads():
        for _ in range(2):
            with pytest.raises(attribution_optout.OptOutUnreadable):
                await discussion_writes.write_item(
                    SPEAKER_SRC, F, _ana_item(), ingested_format="transcript"
                )
    assert written == [] and lists.reads == 1


async def test_a_chat_write_and_a_gated_write_read_no_list(
    monkeypatch: pytest.MonkeyPatch, written: list[dict[str, Any]]
) -> None:
    from server.knowledge.app import source_gate, suppression
    from server.knowledge.domain.attribution_optout import OptOut
    from server.knowledge.domain.legal_holds import HeldSet
    from server.knowledge.domain.source_controls import Controls

    lists = OptOuts(monkeypatch)
    chat = dataclasses.replace(_ana_item(), turn_map=dataclasses.replace(_map(), kind="chat"))
    await discussion_writes.write_item(SRC, F, chat, ingested_format="chat")
    gate = source_gate.Gate(
        SPEAKER_SRC,
        Controls(SPEAKER_SRC.source_id, 0, "all"),
        HeldSet({}, {}),
        WHEN,
        kept_before={},
        known={},
        suppressor=suppression.Suppressor.of("o", []),
        optout=OptOut("o", ()),  # the gate read the list at turn start
    )
    with source_gate.bound(gate):
        await discussion_writes.write_item(
            SPEAKER_SRC, F, _ana_item(), ingested_format="transcript"
        )
    assert lists.reads == 0
    assert [c["content"].startswith("Ana Ruiz: ") for c in written] == [True, True]
