"""`discussion_writes`: the one sync-path write of a meeting or chat item, a turn map
recorded after its row and never failing it, and the head's map carried over a write of
its own text."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

import pytest

from server.knowledge.app import discussion_writes, private_sync, source_sync
from server.knowledge.domain import access_list
from server.knowledge.domain.discussion import DiscussionItem, ItemMeta, TurnMap
from server.knowledge.domain.sources import KnowledgeSource
from server.knowledge.store import documents as documents_repo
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
    assert call["f"] == {**F, "name": "Weekly sync"}
    assert call["f"]["modifiedTime"] == F["modifiedTime"]  # the revision key, byte for byte
    assert (call["uri"], call["content"]) == ("zoom://m/1", "Ana: hi")
    assert call["turn_map"] == _map()
    assert call["source_date"] == WHEN.isoformat()
    assert call["extra_metadata"] is None
    assert call["permissions"] == access_list.UNREAD
    assert call["ingested_format"] == "transcript"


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


def _insert(head: DocumentRow, **over: Any) -> documents_repo.DocumentInsertRow:
    row = documents_repo.build_document_row(
        head, namespace=head.namespace, version=head.version + 1
    )
    return {**row, **over}  # type: ignore[typeddict-item]


async def test_the_heads_map_is_carried_over_its_own_text(stored_maps: list[list[Any]]) -> None:
    head = _doc()
    same = _insert(head, revision=4)
    assert await discussion_writes.carried_maps([(head, same)]) == {
        "zoom://m/1": _map("zoom://m/1")
    }
    assert stored_maps == [[("meetings", "zoom://m/1", 3)]]


async def test_nothing_is_carried_over_other_text_kind_or_document(
    stored_maps: list[list[Any]],
) -> None:
    head = _doc()
    changed = _insert(head, content="Ana: hi!")
    chat = _insert(head, metadata=json.dumps({"source_kind": "slack"}))
    plain = _doc(metadata="{}")
    writes = [(head, changed), (head, chat), (plain, _insert(plain)), (None, _insert(head))]
    assert await discussion_writes.carried_maps(writes) == {}
    assert stored_maps == []
    no_map = _doc(source_uri="zoom://no-map")
    assert await discussion_writes.carried_maps([(no_map, _insert(no_map))]) == {}


async def test_one_read_carries_several_maps(stored_maps: list[list[Any]]) -> None:
    heads = [_doc(source_uri=f"zoom://m/{i}") for i in range(3)]
    carried = await discussion_writes.carried_maps([(h, _insert(h)) for h in heads])
    assert sorted(carried) == ["zoom://m/0", "zoom://m/1", "zoom://m/2"]
    assert len(stored_maps) == 1 and len(stored_maps[0]) == 3
