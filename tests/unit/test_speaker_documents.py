"""The knowledge-plane reads of a speaker preview through their real functions, over
recorded ClickHouse rows and faked Postgres and store row sources: the heads ClickHouse is
still owed under each memory authority, the text a turnless `section` map is read from,
and which Drive sources are mirrored."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import pg
from server.knowledge.app import discussion_reads
from server.knowledge.app import speaker_documents as docs
from server.knowledge.domain.discussion import TurnMap
from server.knowledge.domain.sources import MIRRORED_ACCESS, NAMESPACE_ACCESS, KnowledgeSource
from server.knowledge.store import documents as documents_store
from server.knowledge.store import sources as sources_store
from server.knowledge.store import speaker_matches
from server.knowledge.store.documents import DocumentRow
from tests.unit.ch_fake import RecordingCH

NOW = datetime(2026, 12, 1, tzinfo=UTC)
S7 = "argMax(speaker_keys, version)"


@pytest.fixture
def postgres(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The Postgres memory authority, whose owed-heads statement answers these rows."""
    rows: list[dict[str, Any]] = []

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        assert "loom.knowledge_deliveries" in sql
        return rows[: args[2]]

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    return rows


async def test_the_clickhouse_authority_reads_no_postgres_and_runs_no_s7(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = RecordingCH().install(monkeypatch)  # strict: any read fails the test

    async def no_postgres(*_: Any) -> list[Any]:
        raise AssertionError("a Postgres read under the ClickHouse authority")

    monkeypatch.setattr(pg, "enabled", lambda: False)
    monkeypatch.setattr(pg, "fetch", no_postgres)
    assert await docs.owed_heads("acme", "eng") == []
    assert ch.calls == []


async def test_an_owed_head_carries_its_maps_keys_and_one_without_a_map_is_left_out(
    monkeypatch: pytest.MonkeyPatch, postgres: list[dict[str, Any]]
) -> None:
    postgres += [
        {"source_uri": "zoom://a", "revision": 3, "deleted": False},
        {"source_uri": "zoom://b", "revision": 2, "deleted": True},
        {"source_uri": "zoom://c", "revision": 1, "deleted": False},
    ]
    ch = (
        RecordingCH()
        .on(
            S7,
            [
                {"source_uri": "zoom://a", "revision": 3, "keys": ["email:ana@acme.com"]},
                {"source_uri": "zoom://b", "revision": 2, "keys": ["name:ana ruiz"]},
            ],
        )
        .install(monkeypatch)
    )
    assert await docs.owed_heads("acme", "eng") == [
        docs.OwedHead("zoom://a", 3, False, ("email:ana@acme.com",)),
        docs.OwedHead("zoom://b", 2, True, ("name:ana ruiz",)),
    ]
    [s7] = ch.statements(S7)
    assert s7.params["pairs"] == [("zoom://a", 3), ("zoom://b", 2), ("zoom://c", 1)]
    assert s7.params["limit"] == 3


async def test_nothing_owed_runs_no_s7(
    monkeypatch: pytest.MonkeyPatch, postgres: list[dict[str, Any]]
) -> None:
    ch = RecordingCH().install(monkeypatch)
    assert await docs.owed_heads("acme", "eng") == []
    assert ch.calls == []


async def test_past_1000_owed_heads_none_is_read_in_part(
    monkeypatch: pytest.MonkeyPatch, postgres: list[dict[str, Any]]
) -> None:
    postgres += [
        {"source_uri": f"zoom://{i:04d}", "revision": 1, "deleted": False}
        for i in range(docs.MAX_OWED_HEADS + 1)
    ]
    ch = RecordingCH().install(monkeypatch)
    with pytest.raises(docs.OwedHeadsTooMany):
        await docs.owed_heads("acme", "eng")
    assert ch.calls == []


def _row(uri: str, content: str, metadata: dict[str, Any]) -> DocumentRow:
    return DocumentRow(
        org="acme",
        namespace="eng",
        source_uri=uri,
        doc_id=uri,
        title="Weekly planning",
        content=content,
        tags=["source:Weekly"],
        metadata=json.dumps(metadata),
        version=2,
        revision=2,
        superseded_at=None,
        ingested_at=NOW,
    )


def _section_map() -> TurnMap:
    return TurnMap(
        kind="meeting",
        item_type="meeting_transcript",
        item_time=NOW,
        time_precision="section",
        recording_start=None,
        recording_link="",
        topic="",
        participants=(),
        turns=(),
        low_confidence=(),
        confidence_available=False,
    )


async def test_a_turnless_section_map_is_read_from_the_paragraphs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    transcript = {"ingested_format": "transcript"}
    rows = [
        _row("zoom://a", "Ana Ruiz: we ship on friday\n\nBen: agreed", transcript),
        _row("doc://b", "Ana Ruiz: not a meeting", {}),
    ]

    async def get_many_by_uris(org: str, ns: str, uris: list[str], **_: Any) -> list[DocumentRow]:
        return [r for r in rows if r.source_uri in uris]

    async def turn_maps(org: str, ns: str, keys: Any) -> dict[tuple[str, int], TurnMap]:
        return {("zoom://a", 2): _section_map()}

    monkeypatch.setattr(documents_store, "get_many_by_uris", get_many_by_uris)
    monkeypatch.setattr(discussion_reads, "turn_maps", turn_maps)
    loaded = await docs.load_current("acme", "eng", ["zoom://a", "doc://b"])
    assert list(loaded) == ["zoom://a"]  # a document of no discussion kind is left out
    turns = loaded["zoom://a"].turn_map.turns
    assert [t.speaker for t in turns] == ["Ana Ruiz", "Ben"]
    assert loaded["zoom://a"].source_names == frozenset({"Weekly"})


async def test_an_earlier_listed_documents_labels_are_read_without_its_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A tombstone is named too; the read selects the label columns, never `content`."""
    day = datetime(2026, 11, 4, 15, tzinfo=UTC)
    metadata = json.dumps({"source_modified_at": day.isoformat()})
    rows = [
        {"source_uri": "zoom://a", "version": 3, "superseded_at": NOW, "revision": 3,
         "title": "Board prep", "tags": [], "metadata": metadata},
        {"source_uri": "zoom://b", "version": 1, "superseded_at": None, "revision": 1,
         "title": "Weekly", "tags": [], "metadata": "{}"},
    ]  # fmt: skip
    monkeypatch.setattr(pg, "enabled", lambda: False)
    ch = RecordingCH().on("FROM loom.documents FINAL", rows).install(monkeypatch)
    heads = await docs.heads_of("acme", "eng", ["zoom://a", "zoom://b"])
    assert heads == {
        "zoom://a": docs.HeadLabel("Board prep", 3, day, deleted=True),
        "zoom://b": docs.HeadLabel("Weekly", 1, None, deleted=False),
    }
    [read] = ch.statements("FROM loom.documents FINAL")
    assert "content" not in read.sql
    assert "superseded_at IS NULL" not in read.sql


def _source(name: str, kind: str, access: str = NAMESPACE_ACCESS) -> KnowledgeSource:
    return KnowledgeSource(
        org="acme", namespace="eng", name=name, kind=kind, source_id=f"id-{name}", access=access
    )


async def test_only_a_drive_source_shared_per_file_is_mirrored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    found = [
        _source("Team Drive", "gdrive", MIRRORED_ACCESS),
        _source("Shared Drive", "gdrive"),
        _source("Weekly", "recording"),
    ]
    asked: list[Any] = []

    async def active_sources_in(org: str, namespaces: list[str]) -> list[KnowledgeSource]:
        return found

    async def read_states_of(org: str, sources: Any) -> dict[tuple[str, str], dict[str, str]]:
        asked.append(dict(sources))
        detail = json.dumps({"participants": {"state": "unavailable"}})
        return {("eng", "Weekly"): {"state_value": "", "detail": detail}}

    monkeypatch.setattr(sources_store, "active_sources_in", active_sources_in)
    monkeypatch.setattr(sources_store, "read_states_of", read_states_of)
    srcs = await docs.sources_of("acme", ["eng"])
    assert srcs.mirrored == {"eng": ("Team Drive",)}
    assert srcs.kinds[("eng", "Shared Drive")] == "gdrive"
    assert srcs.participants_unavailable == frozenset({("eng", "Weekly")})
    assert asked == [{("eng", "Weekly"): "id-Weekly"}]  # sync states of recording sources only


async def test_the_uploads_are_asked_for_by_their_empty_tag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An upload carries no `source:` tag, so S4t reads its tag as '' and is asked for ''."""
    asked: list[list[str]] = []

    async def top_labels(org: str, ns: str, **kw: Any) -> set[str]:
        asked.append(list(kw["source_tags"]))
        return set()

    monkeypatch.setattr(speaker_matches, "top_labels", top_labels)
    await docs.top_labels("acme", "eng", source_names=["", "Weekly"], per_source=5)
    assert asked == [["", "source:Weekly"]]
