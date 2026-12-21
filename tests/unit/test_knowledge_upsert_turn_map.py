"""A document write stores its turn map after its row, at the revision the row landed as,
and never fails on it; a write of a discussion head's own text carries the head's map. The
windows of the write snap to the turns of the map it stores: its own, or the head's
carried, read once before the claim and again only for a head that moved."""

from __future__ import annotations

import asyncio
import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from server.cli.ops import rechunk_documents
from server.core.ch import sequential_reads_active
from server.core.errors import ValidationError
from server.core.pg import PostgresUnavailableError
from server.core.pg_lease import PublicationPending
from server.knowledge.api.models_knowledge import (
    KnowledgeBulkAddInput,
    KnowledgeUpdateMetadataInput,
    KnowledgeUpsertInput,
)
from server.knowledge.app import discussion_writes, ingest_run, writes
from server.knowledge.domain import hidden_text
from server.knowledge.domain.discussion import Turn, TurnMap
from server.knowledge.store import chunks as chunks_repo
from server.knowledge.store import documents as documents_repo
from server.knowledge.store.documents import DocumentRow
from server.knowledge.store.pg_documents import HeadMoved
from tests.unit.rechunk_stubs import offline
from tests.unit.source_claims_fake import claims as claims  # the fixture
from tests.unit.test_document_row_builder import _FakeEmbedder
from tests.unit.test_knowledge_writes import _Store

TRANSCRIPT = '{"ingested_format": "transcript"}'
TEXT = "# 00:01–00:04: hi\n\nAna: hi"


def _map(topic: str = "Weekly") -> TurnMap:
    return TurnMap(
        "meeting", "meeting_transcript", None, "turn", None, "", topic, (), (), (), False, 1
    )


def _spoken(topic: str = "Weekly", speaker: str = "Ana") -> TurnMap:
    """`_map` with the one turn of TEXT, spoken by `speaker`."""
    start = TEXT.index("Ana: hi")
    turn = Turn(1, speaker, -1, None, None, None, start, len(TEXT), "", None)
    return replace(_map(topic), turns=(turn,))


def _speakers(chunks: list[dict[str, Any]]) -> list[str]:
    """The speakers line of each chunk row's context ('' for none), checked against the
    speakers its metadata records."""
    lines = []
    for c in chunks:
        line = c["context"].rsplit("\n", 1)[-1]
        line = line if line.startswith("Speakers: ") else ""
        named = json.loads(c["chunk_metadata"]).get("speakers", [])
        assert line == ("Speakers: " + ", ".join(named) if named else ""), (line, named)
        lines.append(line)
    return lines


def _head(uri: str = "zoom://m/1", **over: Any) -> DocumentRow:
    base: dict[str, Any] = {
        "org": "acme",
        "namespace": "team",
        "source_uri": uri,
        "doc_id": "00000000-0000-0000-0000-000000000001",
        "content": TEXT,
        "version": 3,
        "revision": 2,
        "ingested_at": datetime(2026, 9, 19, tzinfo=UTC),
        "metadata": TRANSCRIPT,
    }
    return DocumentRow(**{**base, **over})


class _Maps:
    """The turn maps a write reads and inserts, in order with the document rows."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, store: _Store) -> None:
        self.stored: dict[tuple[str, str, int], TurnMap] = {}
        self.reads: list[list[Any]] = []
        # Whether each read ran as an own write's (`own_write_reads`).
        self.sequential: list[bool] = []
        self.inserts: list[list[tuple[int, str, str]]] = []
        self.documents_before: list[int] = []
        self.fail: Exception | None = None
        self.ticks: list[tuple[str, int]] = []

        async def turn_maps_many(org: str, keys: Any, **_: Any) -> dict[Any, TurnMap]:
            self.reads.append(list(keys))
            self.sequential.append(sequential_reads_active())
            return {k: self.stored[k] for k in keys if k in self.stored}

        async def write_turn_maps(items: Any, **_: Any) -> None:
            self.documents_before.append(len(store.documents))
            if self.fail is not None:
                raise self.fail
            self.inserts.append([(d.revision, d.doc_id, tm.topic) for d, tm in items])

        monkeypatch.setattr(discussion_writes.discussion_turns, "turn_maps_many", turn_maps_many)
        monkeypatch.setattr(discussion_writes.discussion_turns, "write_turn_maps", write_turn_maps)
        monkeypatch.setattr(
            discussion_writes,
            "record_turn_map_write",
            lambda *, outcome, n=1: self.ticks.append((outcome, n)),
        )


def _upsert(content: str = TEXT, **kw: Any) -> Any:
    body = KnowledgeUpsertInput(
        org="acme",
        namespace="team",
        source_uri="zoom://m/1",
        content=content,
        metadata={"ingested_format": "transcript"},
    )
    return asyncio.run(writes.handle_knowledge_upsert(body, **kw))


def test_a_write_stores_its_map_after_its_row_at_the_landed_revision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Store(monkeypatch)
    maps = _Maps(monkeypatch, store)
    _upsert(turn_map=_map())
    (row,) = store.documents
    assert maps.inserts == [[(row["revision"], row["doc_id"], "Weekly")]]
    assert maps.documents_before == [1]  # the row went first
    assert maps.ticks == [("written", 1)]


# The commit errors after which the row is in: its map is written, then the error goes on.
LANDED = pytest.mark.parametrize(
    "landed",
    [PublicationPending(), documents_repo.OlderNotRetired(RuntimeError("retire"))],
    ids=["pending", "not_retired"],
)


def _raising_insert_one(
    monkeypatch: pytest.MonkeyPatch, store: _Store, error: Exception, *, chunked_only: bool = False
) -> None:
    """`insert_one` stores its row, then raises `error`; with `chunked_only`, only for a
    text write's row (a metadata edit's goes in as usual)."""

    async def insert_one(row: Any, **kw: Any) -> None:
        store.documents.append(row)
        if kw.get("chunked") or not chunked_only:
            raise error

    monkeypatch.setattr(documents_repo, "insert_one", insert_one)


@LANDED
def test_a_row_that_is_in_gets_its_map_before_the_error_goes_on(
    monkeypatch: pytest.MonkeyPatch, landed: Exception
) -> None:
    store = _Store(monkeypatch)
    maps = _Maps(monkeypatch, store)
    _raising_insert_one(monkeypatch, store, landed)
    with pytest.raises(type(landed)):
        _upsert(turn_map=_map())
    assert maps.inserts == [
        [(store.documents[0]["revision"], store.documents[0]["doc_id"], "Weekly")]
    ]


def test_a_commit_whose_answer_was_lost_writes_no_map(monkeypatch: pytest.MonkeyPatch) -> None:
    # The row may never have landed: a map without its row would describe no text.
    store = _Store(monkeypatch)
    maps = _Maps(monkeypatch, store)
    lost = PostgresUnavailableError("commit answer lost", outcome_unknown=True)
    _raising_insert_one(monkeypatch, store, lost)
    with pytest.raises(PostgresUnavailableError):
        _upsert(turn_map=_map())
    assert maps.inserts == [] and maps.documents_before == [] and maps.ticks == []


def test_a_map_that_fails_is_deferred_and_the_write_stands(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store(monkeypatch)
    maps = _Maps(monkeypatch, store)
    maps.fail = RuntimeError("ClickHouse is down")
    out = _upsert(turn_map=_map())
    assert out.written and len(store.documents) == 1
    assert maps.ticks == [("deferred", 1)]


def test_the_same_text_again_carries_the_heads_map(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store(monkeypatch, _head())
    maps = _Maps(monkeypatch, store)
    maps.stored[("team", "zoom://m/1", 2)] = _map("carried")
    _upsert()
    (row,) = store.documents
    # Read as the head was: a replica without the head's map would lose it for good.
    assert maps.reads == [[("team", "zoom://m/1", 2)]] and maps.sequential == [True]
    assert maps.inserts == [[(row["revision"], row["doc_id"], "carried")]]
    assert row["revision"] == 3


def test_a_reindex_carries_the_heads_map(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store(monkeypatch, _head())
    maps = _Maps(monkeypatch, store)
    maps.stored[("team", "zoom://m/1", 2)] = _map("carried")
    edit = KnowledgeUpdateMetadataInput(
        org="acme", namespace="team", source_uri="zoom://m/1", title="Renamed", reindex=True
    )
    asyncio.run(writes.handle_knowledge_update_metadata(edit))
    assert [[topic for *_k, topic in call] for call in maps.inserts] == [["carried"]]


def test_a_pending_reindex_still_writes_the_carried_map(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store(monkeypatch, _head())
    maps = _Maps(monkeypatch, store)
    maps.stored[("team", "zoom://m/1", 2)] = _map("carried")
    _raising_insert_one(monkeypatch, store, PublicationPending(), chunked_only=True)
    edit = KnowledgeUpdateMetadataInput(
        org="acme", namespace="team", source_uri="zoom://m/1", title="Renamed", reindex=True
    )
    with pytest.raises(PublicationPending):
        asyncio.run(writes.handle_knowledge_update_metadata(edit))
    reindexed = store.documents[-1]
    assert maps.inserts == [[(reindexed["revision"], reindexed["doc_id"], "carried")]]


def test_a_reindex_of_an_ingested_upload_is_refused_before_any_map_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Store(monkeypatch, _head(format="json", ingestion_id="job-1"))
    maps = _Maps(monkeypatch, store)
    maps.stored[("team", "zoom://m/1", 2)] = _map("carried")
    edit = KnowledgeUpdateMetadataInput(
        org="acme", namespace="team", source_uri="zoom://m/1", title="Renamed", reindex=True
    )
    with pytest.raises(ValidationError, match="ingested from a file") as refused:
        asyncio.run(writes.handle_knowledge_update_metadata(edit))
    assert (refused.value.code, refused.value.status_code) == ("VALIDATION_FAILED", 422)
    assert (maps.reads, maps.inserts, store.documents) == ([], [], [])


def test_a_rechunk_carries_the_heads_map(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store(monkeypatch, _head())
    maps = _Maps(monkeypatch, store)
    maps.stored[("team", "zoom://m/1", 2)] = _map("carried")

    async def listed(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [{"source_uri": "zoom://m/1", "ingested_at": _head().ingested_at}]

    monkeypatch.setattr(documents_repo, "live_addresses", listed)
    offline(monkeypatch, _FakeEmbedder())
    out = asyncio.run(rechunk_documents("acme", "team", dry_run=False))
    assert (out.rewritten, out.failed) == (1, [])
    (row,) = store.documents
    assert maps.reads == [[("team", "zoom://m/1", 2)]]
    assert maps.inserts == [[(row["revision"], row["doc_id"], "carried")]]


def test_a_metadata_edit_without_reindex_writes_no_map(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store(monkeypatch, _head())
    maps = _Maps(monkeypatch, store)
    maps.stored[("team", "zoom://m/1", 2)] = _map("carried")
    edit = KnowledgeUpdateMetadataInput(
        org="acme", namespace="team", source_uri="zoom://m/1", title="Renamed"
    )
    asyncio.run(writes.handle_knowledge_update_metadata(edit))
    assert maps.inserts == []


@pytest.mark.parametrize(
    ("head", "content"),
    [
        (_head(), TEXT + "!"),  # one character changed
        (_head(metadata="{}"), TEXT),  # no discussion
        (None, TEXT),  # a new address
    ],
    ids=["changed", "plain", "new"],
)
def test_nothing_is_carried_without_the_heads_own_text(
    monkeypatch: pytest.MonkeyPatch, head: DocumentRow | None, content: str
) -> None:
    store = _Store(monkeypatch, head)
    maps = _Maps(monkeypatch, store)
    maps.stored[("team", "zoom://m/1", 2)] = _map("carried")
    _upsert(content)
    assert maps.reads == [] and maps.inserts == []


def test_a_head_without_a_map_carries_none(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store(monkeypatch, _head())
    maps = _Maps(monkeypatch, store)
    _upsert()
    assert len(maps.reads) == 1 and maps.inserts == []


# A bulk add over four discussion heads: three entries store their head's own text again,
# and `zoom://d` changes one character.
_BULK = ("zoom://a", "zoom://b", "zoom://c", "zoom://d")


def _bulk_world(
    monkeypatch: pytest.MonkeyPatch, *, heads: bool = True, moved: tuple[str, ...] = ()
) -> tuple[_Store, _Maps]:
    """The store and the maps under a bulk add: each address of `_BULK` a head whose map is
    stored, or, without `heads`, every address new. An address of `moved` holds the same
    text at the next revision under the claim, with a map of its own (`<uri> moved`)."""
    store = _Store(monkeypatch)
    held = {u: _head(u) for u in _BULK} if heads else {}
    again = {u: _head(u, version=4, revision=3) for u in moved}

    async def get_one(org: str, ns: str, uri: str, **_: Any) -> DocumentRow | None:
        return again.get(uri, held.get(uri))

    async def get_many(org: str, ns: str, uris: list[str], **kw: Any) -> list[DocumentRow]:
        now = {**held, **again} if kw.get("own_write") else held  # under the claim
        return [now[u] for u in uris if u in now]

    async def retired(*_: Any, **__: Any) -> None:
        return None

    monkeypatch.setattr(documents_repo, "get_one", get_one)
    monkeypatch.setattr(documents_repo, "get_many_by_uris", get_many)
    monkeypatch.setattr(chunks_repo, "retire_versions", retired)
    maps = _Maps(monkeypatch, store)
    for u in held:
        maps.stored[("team", u, 2)] = _spoken(u)
    for u in again:
        maps.stored[("team", u, 3)] = _spoken(f"{u} moved", speaker="Ben")
    return store, maps


def _bulk_add(guarded: str = "") -> Any:
    """`knowledge.bulk_add` of `_BULK`, `guarded` sent with the head's revision and a new
    title (with the same title and text the head holds it, and nothing is written)."""
    entries = [
        {
            "source_uri": u,
            "content": TEXT + "!" if u == "zoom://d" else TEXT,
            "metadata": json.loads(TRANSCRIPT),
            **({"expected_revision": 2, "title": "Renamed"} if u == guarded else {}),
        }
        for u in _BULK
    ]
    body = KnowledgeBulkAddInput(org="acme", namespace="team", entries=entries)
    return asyncio.run(writes.handle_knowledge_bulk_add(body))


def _carried(maps: _Maps) -> list[list[str]]:
    return [sorted(topic for *_k, topic in call) for call in maps.inserts]


def test_a_bulk_add_carries_each_heads_map_in_one_read_and_one_insert(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, maps = _bulk_world(monkeypatch)
    _bulk_add()
    assert len(maps.reads) == 1 and len(maps.reads[0]) == 3 and maps.sequential == [True]
    assert _carried(maps) == [["zoom://a", "zoom://b", "zoom://c"]]
    # The entries that store their head's text snap to its turns; the changed one does not.
    by_uri = {c["source_uri"]: _speakers([c]) for c in store.chunks}
    assert by_uri == {
        "zoom://a": ["Speakers: Ana"],
        "zoom://b": ["Speakers: Ana"],
        "zoom://c": ["Speakers: Ana"],
        "zoom://d": [""],
    }


def test_a_bulk_head_that_moved_under_the_claim_is_read_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _store, maps = _bulk_world(monkeypatch, moved=("zoom://b",))
    _bulk_add()
    assert [len(r) for r in maps.reads] == [3, 1]
    assert maps.reads[1] == [("team", "zoom://b", 3)]
    assert _carried(maps) == [["zoom://a", "zoom://b moved", "zoom://c"]]


@LANDED
def test_a_bulk_commit_whose_rows_are_in_writes_their_maps_then_raises(
    monkeypatch: pytest.MonkeyPatch, landed: Exception
) -> None:
    store, maps = _bulk_world(monkeypatch)

    async def insert_many(rows: list[Any], **_: Any) -> int:
        store.documents.extend(rows)
        raise landed

    monkeypatch.setattr(documents_repo, "insert_many", insert_many)
    with pytest.raises(type(landed)):
        _bulk_add()
    assert _carried(maps) == [["zoom://a", "zoom://b", "zoom://c"]]
    assert maps.documents_before == [4]  # after the rows


def test_a_bulk_commit_whose_answer_was_lost_writes_no_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, maps = _bulk_world(monkeypatch)

    async def insert_many(rows: list[Any], **_: Any) -> int:
        raise PostgresUnavailableError("commit answer lost", outcome_unknown=True)

    monkeypatch.setattr(documents_repo, "insert_many", insert_many)
    with pytest.raises(PostgresUnavailableError):
        _bulk_add()
    assert maps.inserts == [] and maps.documents_before == []


def test_a_guarded_entry_the_commit_takes_out_gets_no_map(monkeypatch: pytest.MonkeyPatch) -> None:
    store, maps = _bulk_world(monkeypatch)
    commits: list[list[str]] = []

    async def insert_many(rows: list[Any], **_: Any) -> int:
        commits.append([r["source_uri"] for r in rows])
        if len(commits) == 1:  # a writer that takes no claim moved the guarded head
            raise HeadMoved("zoom://b")
        store.documents.extend(rows)
        return len(rows)

    monkeypatch.setattr(documents_repo, "insert_many", insert_many)
    out = _bulk_add(guarded="zoom://b")
    assert commits[1] == ["zoom://a", "zoom://c", "zoom://d"]
    assert _carried(maps) == [["zoom://a", "zoom://c"]]
    assert {o.source_uri: o.outcome for o in out.outcomes or []}["zoom://b"] == "conflict"


def test_a_bulk_add_of_new_addresses_reads_and_writes_no_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store, maps = _bulk_world(monkeypatch, heads=False)
    _bulk_add()
    assert len(store.documents) == 4
    assert maps.reads == [] and maps.inserts == [] and maps.documents_before == []


def test_the_callers_map_snaps_the_windows_and_is_stored(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store(monkeypatch, _head())
    maps = _Maps(monkeypatch, store)
    maps.stored[("team", "zoom://m/1", 2)] = _spoken("carried", speaker="Ben")
    _upsert(turn_map=_spoken("sent"))
    (row,) = store.documents
    # The map sent reaches both the windows and the row's map; no head's map is read.
    assert _speakers(store.chunks) == ["Speakers: Ana"]
    assert maps.reads == [] and maps.inserts == [[(row["revision"], row["doc_id"], "sent")]]


def test_the_same_text_again_snaps_to_the_heads_turns(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store(monkeypatch, _head())
    maps = _Maps(monkeypatch, store)
    maps.stored[("team", "zoom://m/1", 2)] = _spoken("carried")
    _upsert()
    (row,) = store.documents
    assert _speakers(store.chunks) == ["Speakers: Ana"]
    # One read before the claim serves the windows and the stored map: the head is the
    # row read then.
    assert maps.reads == [[("team", "zoom://m/1", 2)]] and maps.sequential == [True]
    assert maps.inserts == [[(row["revision"], row["doc_id"], "carried")]]


def test_other_text_reads_no_map_and_names_no_speaker(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store(monkeypatch, _head())
    maps = _Maps(monkeypatch, store)
    maps.stored[("team", "zoom://m/1", 2)] = _spoken("carried")
    _upsert(TEXT + "!")
    assert _speakers(store.chunks) == [""] and maps.reads == []


def test_a_head_that_moved_under_the_claim_carries_its_own_map(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A writer that takes no claim stored the same text again between the write's first
    read and its claim: the windows keep the map read first, and the row stores the map of
    the head it lands over."""
    store = _Store(monkeypatch, _head())
    maps = _Maps(monkeypatch, store)
    maps.stored[("team", "zoom://m/1", 2)] = _spoken("first")
    maps.stored[("team", "zoom://m/1", 3)] = _spoken("moved", speaker="Ben")
    moved = _head(version=4, revision=3)
    reads = iter([_head()])

    async def get_one(*_: Any, **__: Any) -> DocumentRow:
        if store.documents:
            return DocumentRow(**store.documents[-1])
        return next(reads, moved)

    async def get_many(*_: Any, **__: Any) -> list[DocumentRow]:
        return [await get_one()]

    monkeypatch.setattr(documents_repo, "get_one", get_one)
    monkeypatch.setattr(documents_repo, "get_many_by_uris", get_many)
    _upsert()
    (row,) = store.documents
    assert _speakers(store.chunks) == ["Speakers: Ana"]
    assert maps.reads == [[("team", "zoom://m/1", 2)], [("team", "zoom://m/1", 3)]]
    assert maps.inserts == [[(row["revision"], row["doc_id"], "moved")]]
    assert row["revision"] == 4


def test_a_recut_of_a_discussion_snaps_to_its_live_map(monkeypatch: pytest.MonkeyPatch) -> None:
    store = _Store(monkeypatch, _head())
    maps = _Maps(monkeypatch, store)
    maps.stored[("team", "zoom://m/1", 2)] = _spoken("live")
    monkeypatch.setattr("server.embedding.get_embedder", lambda: _FakeEmbedder())

    async def vectors(job: Any, inputs: list[str], embedder: Any, **_: Any) -> Any:
        return [[0.0] * embedder.dim for _ in inputs], 0

    monkeypatch.setattr(ingest_run, "_vectors", vectors)
    live = _head()
    r = ingest_run._Recheck(live, hidden_text.Rendered(TEXT, (), {}), True, None, "")  # type: ignore[arg-type]
    rows, content_class = asyncio.run(ingest_run._recut_rows({}, r, version=4))
    assert content_class == "transcript" and _speakers(rows) == ["Speakers: Ana"]
    assert maps.reads == [[("team", "zoom://m/1", 2)]] and maps.inserts == []
