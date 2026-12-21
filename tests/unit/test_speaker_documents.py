"""The knowledge-plane reads of a speaker preview through their real functions, over
recorded ClickHouse rows and faked Postgres and store row sources: the heads ClickHouse is
still owed under each memory authority, the text a turnless `section` map is read from,
and which sources a namespace's mirror line names."""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core import pg
from server.core.ch import sequential_reads_active
from server.knowledge.app import discussion_reads
from server.knowledge.app import mirrors as app_mirrors
from server.knowledge.app import speaker_documents as docs
from server.knowledge.domain.assigned_source import assigned_prefix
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


def _mirrors(monkeypatch: pytest.MonkeyPatch, *found: tuple[str, str]) -> RecordingCH:
    """The mirror registry holding each (mirror, namespace) of `found` live, answered in
    name order as its read sorts them; a read not on every replica's writes fails."""

    def live(sql: str, params: dict[str, Any]) -> list[dict[str, str]]:
        assert sequential_reads_active() and "NOT deleted" in sql
        return [
            {"mirror": m, "namespace": ns} for m, ns in sorted(found) if ns in params["namespaces"]
        ]

    monkeypatch.setattr(pg, "enabled", lambda: False)
    return RecordingCH().on("FROM loom.knowledge_mirrors FINAL", live).install(monkeypatch)


async def test_only_a_source_shared_per_item_is_on_its_namespaces_mirror(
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
    _mirrors(monkeypatch, ("acl-mirror", "eng"))
    srcs = await docs.sources_of("acme", ["eng"])
    assert srcs.mirrors == {"eng": {"acl-mirror": ("Team Drive",)}}
    assert srcs.kinds[("eng", "Shared Drive")] == "gdrive"
    assert srcs.participants_unavailable == frozenset({("eng", "Weekly")})
    assert asked == [{("eng", "Weekly"): "id-Weekly"}]  # sync states of recording sources only


async def test_a_namespace_with_two_live_mirrors_is_lined_by_the_one_the_sync_reads(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the preview picks a namespace's mirror by a rule of its own, or off the
    writes of other replicas: its line would name a mirror the sync keeps no copy in."""

    async def active_sources_in(org: str, namespaces: list[str]) -> list[KnowledgeSource]:
        return [_source("Team Drive", "gdrive", MIRRORED_ACCESS)]

    monkeypatch.setattr(sources_store, "active_sources_in", active_sources_in)
    ch = _mirrors(monkeypatch, ("acl-b", "eng"), ("acl-a", "eng"))
    srcs = await docs.sources_of("acme", ["eng"])
    synced = await app_mirrors.live_mirror("acme", "eng")
    assert synced == "acl-a"
    assert srcs.mirrors == {"eng": {synced: ("Team Drive",)}}
    assert len(ch.statements("loom.knowledge_mirrors")) == 2  # one read each


def _worker(name: str, ns: str = "eng") -> KnowledgeSource:
    """A source assigned to a worker at namespace access, as one switched off `mirrored`
    is."""
    return replace(
        _source(name, "mcp"),
        namespace=ns,
        source_id=f"id-{ns}-{name}",
        credential_mode="worker",
        worker_subject="sa:acme:worker",
    )


def _copies(left: dict[tuple[str, str], int]) -> Any:
    """The ClickHouse count of the live copies each asked source holds in one mirror,
    `left` holding (mirror, source id) -> copies; a read not on every replica's writes
    fails."""

    def count(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        assert sequential_reads_active()  # as the retirement counts them
        asked = {v for k, v in params.items() if k.startswith("range")}
        return [
            {"copy_source": source_id, "n": n}
            for (mirror, source_id), n in left.items()
            if mirror == params["ns"] and assigned_prefix(source_id) in asked and n
        ]

    return count


_COUNT = "count() AS n FROM loom.documents"


async def test_a_worker_source_switched_to_the_namespace_is_lined_while_copies_are_left(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a namespace whose only per-item source, one assigned to a worker and
    switched to namespace access, answers no mirror line while copies the switch left in
    the mirror wait to be retired, when the line does not name it as retiring, when the
    line stays once they are retired or names a worker's source never mirrored, or when a
    namespace-wide source not assigned to a worker is put on the line."""
    switched, never = _worker("Notes"), _worker("Wiki")
    left = {("acl-mirror", switched.source_id): 2}

    async def active_sources_in(org: str, namespaces: list[str]) -> list[KnowledgeSource]:
        return [switched, never, _source("Shared Drive", "gdrive")]

    monkeypatch.setattr(sources_store, "active_sources_in", active_sources_in)
    _mirrors(monkeypatch, ("acl-mirror", "eng")).on(_COUNT, _copies(left))
    srcs = await docs.sources_of("acme", ["eng"])
    assert srcs.mirrors == {"eng": {"acl-mirror": ("Notes",)}}
    assert srcs.retiring == frozenset({("eng", "Notes")})
    left.clear()  # the retirement retired them
    srcs = await docs.sources_of("acme", ["eng"])
    assert (srcs.mirrors, srcs.retiring) == ({}, frozenset())


async def test_the_copies_left_in_each_mirror_are_counted_in_one_read_a_mirror(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the copies a switch left are counted one source at a time: every worker
    source at namespace access in a namespace with a mirror would cost a statement, under
    the Postgres authority two or three, before any namespace block starts."""
    eng = [_worker(name) for name in ("Notes", "Wiki", "Specs")]
    ops = [_worker(name, "ops") for name in ("Runbooks", "Tickets")]
    left = {("acl-eng", eng[0].source_id): 2, ("acl-ops", ops[1].source_id): 1}

    async def active_sources_in(org: str, namespaces: list[str]) -> list[KnowledgeSource]:
        return [*eng, _source("Team Drive", "gdrive", MIRRORED_ACCESS), *ops]

    monkeypatch.setattr(sources_store, "active_sources_in", active_sources_in)
    ch = _mirrors(monkeypatch, ("acl-eng", "eng"), ("acl-ops", "ops")).on(_COUNT, _copies(left))
    srcs = await docs.sources_of("acme", ["eng", "ops"])
    assert srcs.mirrors == {
        "eng": {"acl-eng": ("Notes", "Team Drive")},
        "ops": {"acl-ops": ("Tickets",)},
    }
    assert srcs.retiring == frozenset({("eng", "Notes"), ("ops", "Tickets")})
    counts = ch.statements(_COUNT)
    assert sorted(c.params["ns"] for c in counts) == ["acl-eng", "acl-ops"]  # one a mirror
    by_mirror = {c.params["ns"]: c.params["limit"] for c in counts}
    assert by_mirror == {"acl-eng": 3, "acl-ops": 2}  # each for all of its sources


async def test_under_postgres_one_owed_read_a_mirror_comes_first_and_spares_the_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the copies owed to ClickHouse are read one source at a time, after the
    count (a copy published between the two reads would be missed by both), or when a
    source with a copy owed is counted again: it holds one whatever ClickHouse holds, so a
    mirror whose sources all owe one sends no count."""
    eng = [_worker(name) for name in ("Notes", "Wiki", "Specs")]
    ops = [_worker(name, "ops") for name in ("Runbooks",)]
    sales = [_worker(name, "sales") for name in ("Leads", "Quotes")]
    owed = {("acl-eng", assigned_prefix(eng[1].source_id))}
    owed |= {("acl-sales", assigned_prefix(s.source_id)) for s in sales}
    left = {("acl-eng", eng[0].source_id): 2}
    order: list[str] = []

    async def active_sources_in(org: str, namespaces: list[str]) -> list[KnowledgeSource]:
        return [*eng, *ops, *sales]

    async def mirrors_of(org: str, namespaces: list[str], *, live_only: bool) -> dict[str, str]:
        return {"acl-eng": "eng", "acl-ops": "ops", "acl-sales": "sales"}

    async def fetch(sql: str, *args: Any) -> list[dict[str, Any]]:
        assert "loom.knowledge_deliveries" in sql
        order.append(f"pg {args[1]} {len(args[3])}")
        return [{"lo": p} for p in args[3] if (args[1], p) in owed]

    def count(sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
        order.append(f"ch {params['ns']} {params['limit']}")
        return _copies(left)(sql, params)

    monkeypatch.setattr(pg, "enabled", lambda: True)
    monkeypatch.setattr(pg, "fetch", fetch)
    monkeypatch.setattr(sources_store, "active_sources_in", active_sources_in)
    monkeypatch.setattr(app_mirrors, "mirrors_of", mirrors_of)
    RecordingCH().on(_COUNT, count).install(monkeypatch)
    srcs = await docs.sources_of("acme", ["eng", "ops", "sales"])
    assert srcs.mirrors == {
        "eng": {"acl-eng": ("Notes", "Wiki")},
        "sales": {"acl-sales": ("Leads", "Quotes")},
    }
    # Each mirror's owed read for all its sources, then the count of those owing none.
    assert sorted(order) == [
        "ch acl-eng 2",
        "ch acl-ops 1",
        "pg acl-eng 3",
        "pg acl-ops 1",
        "pg acl-sales 2",
    ]
    assert order.index("pg acl-eng 3") < order.index("ch acl-eng 2")
    assert order.index("pg acl-ops 1") < order.index("ch acl-ops 1")


async def test_a_namespace_past_the_counted_mirrors_is_uncounted_and_answers_none(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the copies left in mirrors are counted in every mirror, however many the
    namespaces hold, when a mirror with nothing to count takes a place in the bound, or
    when a namespace whose mirror was not counted answers a mirror line or any source as
    if it had been checked."""
    monkeypatch.setattr(docs, "MAX_MIRRORS_COUNTED", 2)
    found = {
        "a": [_worker("Notes", "a"), _worker("Wiki", "a")],
        "b": [_source("Team Drive", "gdrive", MIRRORED_ACCESS)],  # nothing to count
        "c": [_worker("Notes", "c")],
        "d": [_worker("Notes", "d"), _source("Weekly", "slack")],
    }
    left = {(f"acl-{ns}", s.source_id): 1 for ns, srcs in found.items() for s in srcs}

    async def active_sources_in(org: str, namespaces: list[str]) -> list[KnowledgeSource]:
        return [replace(s, namespace=ns) for ns in namespaces for s in found[ns]]

    monkeypatch.setattr(sources_store, "active_sources_in", active_sources_in)
    ch = _mirrors(monkeypatch, *((f"acl-{ns}", ns) for ns in found))
    ch.on(_COUNT, _copies(left))
    srcs = await docs.sources_of("acme", list(found))
    # a's and c's are the two mirrors counted: d's is past them.
    assert srcs.uncounted == frozenset({"d"})
    assert srcs.mirrors == {
        "a": {"acl-a": ("Notes", "Wiki")},
        "b": {"acl-b": ("Team Drive",)},
        "c": {"acl-c": ("Notes",)},
    }
    assert {ns for ns, _ in srcs.kinds} == {"a", "b", "c"}
    assert [c.params["ns"] for c in ch.statements(_COUNT)] == ["acl-a", "acl-c"]


async def test_a_namespace_previewed_alone_is_counted_whatever_sources_it_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the bound counts sources rather than mirrors: a namespace holding many
    worker sources at namespace access would then be uncounted on every preview, even
    previewed alone. Its one mirror is counted in one statement for every 500 sources."""
    many = [_worker(f"Source {n:03}") for n in range(sources_store._COUNT_SOURCES + 1)]
    left = {("acl-mirror", s.source_id): 1 for s in many}

    async def active_sources_in(org: str, namespaces: list[str]) -> list[KnowledgeSource]:
        return many

    monkeypatch.setattr(sources_store, "active_sources_in", active_sources_in)
    ch = _mirrors(monkeypatch, ("acl-mirror", "eng")).on(_COUNT, _copies(left))
    srcs = await docs.sources_of("acme", ["eng"])
    assert srcs.uncounted == frozenset()
    assert srcs.mirrors == {"eng": {"acl-mirror": tuple(s.name for s in many)}}
    assert [c.params["limit"] for c in ch.statements(_COUNT)] == [
        sources_store._COUNT_SOURCES,
        1,
    ]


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


async def test_s8_past_its_bound_in_one_namespace_leaves_only_that_one_unread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when S8 answers a namespace's ids in part, answers one past its bound as read,
    or lets a busy namespace take another's share: a thread keyed only by an id it did not
    read would be missing from an answer that reads as complete, or a namespace email alone
    would search would be left unsearched."""
    held = {"a": docs.MAX_STORED_IDS, "b": docs.MAX_STORED_IDS + 1, "c": 1}
    asked: list[int] = []

    async def stored_ids(org: str, namespaces: Any, emails: Any, **kw: Any) -> list[Any]:
        asked.append(kw["limit_by"])
        return [
            docs.StoredId(ns, f"U{i:04d}", "ana@acme.com")
            for ns in namespaces
            for i in range(min(held[ns], kw["limit_by"]))
        ]

    monkeypatch.setattr(speaker_matches, "stored_ids", stored_ids)
    found, cut = await docs.stored_ids("acme", ["a", "b", "c"], ["ana@acme.com"])
    counted: dict[str, int] = {}
    for r in found:
        counted[r.namespace] = counted.get(r.namespace, 0) + 1
    assert counted == {"a": docs.MAX_STORED_IDS, "c": 1}
    assert (cut, asked) == ({"b"}, [docs.MAX_STORED_IDS + 1])
