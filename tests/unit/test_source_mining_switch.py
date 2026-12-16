"""A shared source's `mine_decisions` switch: what add and update store, what list and
inspect answer, and which documents the sync pass's extraction leg mines, over the
in-memory registries of the source ops' and the sync pass's tests."""

from __future__ import annotations

import asyncio
import dataclasses
import json
from typing import Any

import pytest

from server.core.errors import BadConfigError
from server.knowledge.api.models_sources import (
    KnowledgeSourceAddInput,
    KnowledgeSourceInspectInput,
    KnowledgeSourceListInput,
    KnowledgeSourceUpdateInput,
)
from server.knowledge.app import source_sync
from server.knowledge.app import sources as app
from server.knowledge.domain import sources as domain
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.store import sources as store
from server.memory.app.decision_extract import ExtractReport
from tests.unit.ch_fake import RecordingCH
from tests.unit.test_knowledge_source_sync import DOCS, _detail, _file, _source, _World
from tests.unit.test_knowledge_source_sync import world as world  # the fixture
from tests.unit.test_knowledge_sources import FOLDER, NS, ORG, _add, _Store
from tests.unit.test_knowledge_sources import fake as fake  # the fixture
from tests.unit.test_source_uri_prefix import _assigned

OTHER_FOLDER = "2QrStUvWxYzAbCdEf"
REVISIONS = ("2026-01-01T00:00:00.000Z", "2026-01-02T00:00:00.000Z", "2026-01-03T00:00:00.000Z")


def _uri(file_id: str) -> str:
    return f"https://docs.example.com/document/d/{file_id}/edit"


def _update(**kw: Any) -> KnowledgeSourceUpdateInput:
    return KnowledgeSourceUpdateInput(org=ORG, namespace=NS, name="design-decks", **kw)


def _stored(fake: _Store) -> KnowledgeSource:
    return fake.rows[(ORG, NS, "design-decks")]


def _listed(org: str = ORG, namespace: str = NS) -> dict[str, Any]:
    out = asyncio.run(
        app.handle_knowledge_source_list(KnowledgeSourceListInput(org=org, namespace=namespace))
    )
    return {entry.name: entry for entry in out.sources}


def _mined(world: _World) -> list[str]:
    return [uri for uri, _actor, _attribution in world.mined]


def _switch(world: _World, name: str, mine: bool) -> None:
    world.sources = [
        dataclasses.replace(s, mine_decisions=mine) if s.name == name else s for s in world.sources
    ]


def test_off_stops_the_extraction_leg_for_that_source_only(world: _World) -> None:
    """A switch that stopped the whole leg, or none of it, fails here: the source that
    is off has its documents written and none mined, and its neighbour's are mined."""
    _switch(world, "decks", False)
    world.sources.append(_source("notes", source_id="id-notes"))
    world.docs[_uri("doc2")] = {
        "actor": SYNC_WORKER_ACTOR,
        "tags": ["source:notes"],
        "metadata": {"ingested_from": "doc2", "source_revision": REVISIONS[1]},
    }
    # Each source lists both files and writes only its own.
    world.files = [_file("doc1", DOCS, REVISIONS[0]), _file("doc2", DOCS, REVISIONS[1])]
    result = asyncio.run(source_sync.run_sync())
    assert "source:decks" in world.docs[_uri("doc1")]["tags"]
    assert _mined(world) == [_uri("doc2")]
    assert (result.extracted, result.extract_deferred, result.failed) == (1, 0, 0)
    # The leg records nothing for the source it leaves out.
    assert "pending_extract" not in _detail(world, "decks")


def test_off_leaves_mined_decisions_in_place(world: _World) -> None:
    """Turning mining off must write nothing about what was mined: a switch that ran
    the extraction once more (which rewrites or retires the document's decisions), or
    that cleared the mined map, fails here."""
    world.files = [_file("doc1", DOCS, REVISIONS[0])]
    asyncio.run(source_sync.run_sync())
    before = _detail(world)
    assert _mined(world) == [_uri("doc1")] and before["mined"]
    _switch(world, "decks", False)
    # The document changes at its store: the copy is written again and not mined.
    world.files = [_file("doc1", DOCS, REVISIONS[1])]
    result = asyncio.run(source_sync.run_sync())
    assert world.docs[_uri("doc1")]["metadata"]["source_revision"] == REVISIONS[1]
    assert _mined(world) == [_uri("doc1")] and result.extracted == 0
    after = _detail(world)
    kept = ("mined", "last_extracted_at", "extracted", "flagged_pinned")
    assert {k: after.get(k) for k in kept} == {k: before.get(k) for k in kept}
    # On again, the changed document is mined at its new revision.
    _switch(world, "decks", True)
    asyncio.run(source_sync.run_sync())
    assert _mined(world) == [_uri("doc1"), _uri("doc1")]


@pytest.mark.parametrize("kind", domain.KINDS)
def test_the_default_is_on_for_the_four_kinds(kind: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """A source added without the field, and a row written before the key existed, mine:
    a default of off, or a read that takes a missing key for off, fails here."""
    body = {"org": ORG, "namespace": NS, "name": "d", "kind": kind, "credential": "c"}
    assert KnowledgeSourceAddInput(**body).mine_decisions is True
    config = {"folder_ids": [FOLDER]} if kind == "gdrive" else {}
    src = KnowledgeSource(
        org=ORG, namespace=NS, name="d", kind=kind, source_id="id-d", config=config
    )
    assert domain.mines(src)
    ch = RecordingCH()
    ch.install(monkeypatch)
    asyncio.run(store.insert_source(src))
    [row] = ch.inserted("knowledge_sources")
    # The bytes a build without the key writes, which it reads back as on.
    assert row["options_json"] == "{}"
    assert domain.mines(store._source(row))
    assert domain.mines(store._source({**row, "options_json": ""}))
    # Off is the one stored value, and it reads back off.
    asyncio.run(store.insert_source(dataclasses.replace(src, mine_decisions=False)))
    off = ch.inserted("knowledge_sources")[-1]
    assert json.loads(off["options_json"]) == {"mine_decisions": False}
    assert not domain.mines(store._source(off))


def test_update_without_the_field_keeps_the_stored_value(fake: _Store) -> None:
    """An update of the items that rewrote the row with the default would turn mining
    back on; the field alone changes it, with no probe and no listing asked for."""
    asyncio.run(app.handle_knowledge_source_add(_add(mine_decisions=False)))
    assert _stored(fake).mine_decisions is False
    assert _listed()["design-decks"].mine_decisions is False
    added = {"type": "folder", "id": OTHER_FOLDER}
    asyncio.run(app.handle_knowledge_source_update(_update(add_items=[added])))
    assert len(_stored(fake).items) == 2 and _stored(fake).mine_decisions is False
    probes, state = len(fake.probes), dict(fake.states)
    out = asyncio.run(app.handle_knowledge_source_update(_update(mine_decisions=True)))
    stored = _stored(fake)
    assert stored.mine_decisions is True and out.items == stored.items and len(stored.items) == 2
    assert (out.added, out.removed) == ([], [])
    assert len(fake.probes) == probes and fake.states == state
    inspected = asyncio.run(
        app.handle_knowledge_source_inspect(
            KnowledgeSourceInspectInput(org=ORG, namespace=NS, name="design-decks")
        )
    )
    assert inspected.mine_decisions is True
    # One call changes the items and the switch in one row.
    asyncio.run(
        app.handle_knowledge_source_update(_update(remove_items=[added], mine_decisions=False))
    )
    assert len(_stored(fake).items) == 1 and _stored(fake).mine_decisions is False


def test_the_switch_is_set_on_a_source_with_no_items(fake: _Store) -> None:
    """A recording source has no items to update, so a switch that went through the
    items check would refuse it (BAD_KIND)."""
    config = {"provider": "zoom", "ids": ["123456789"]}
    asyncio.run(
        app.handle_knowledge_source_add(
            _add(kind="recording", config=config, credential='{"account_id": "a"}')
        )
    )
    asyncio.run(app.handle_knowledge_source_update(_update(mine_decisions=False)))
    assert _stored(fake).mine_decisions is False and _stored(fake).config == config


def test_an_assigned_source_reports_off_and_refuses_on(fake: _Store) -> None:
    """A source a document worker fills is never mined: an answer of true, or an update
    that accepted true, would promise mining that no pass does."""
    src = _assigned()
    fake.rows[(src.org, src.namespace, src.name)] = src
    assert not domain.mines(src)
    assert _listed(src.org, src.namespace)[src.name].mine_decisions is False
    turn_on = KnowledgeSourceUpdateInput(
        org=src.org, namespace=src.namespace, name=src.name, mine_decisions=True
    )
    with pytest.raises(BadConfigError) as refused:
        asyncio.run(app.handle_knowledge_source_update(turn_on))
    assert refused.value.status_code == 422
    assert str(refused.value) == "A source filled by a document worker is never mined."
    assert fake.rows[(src.org, src.namespace, src.name)] is src
    # A mirrored source is not mined either, and says so the same way.
    mirrored = dataclasses.replace(
        _stored_native(), access=domain.MIRRORED_ACCESS, mine_decisions=True
    )
    fake.rows[(ORG, NS, mirrored.name)] = mirrored
    assert _listed()[mirrored.name].mine_decisions is False
    with pytest.raises(BadConfigError):
        asyncio.run(app.handle_knowledge_source_update(_update(mine_decisions=True)))


def _stored_native() -> KnowledgeSource:
    config = {"folder_ids": [FOLDER]}
    return KnowledgeSource(
        org=ORG,
        namespace=NS,
        name="design-decks",
        kind="gdrive",
        source_id="id-design-decks",
        config=config,
        items=domain.items_from_config("gdrive", config),
    )


def test_pending_extract_is_zero_when_off(fake: _Store) -> None:
    """The count a pass left before the switch went off describes documents that no
    longer wait: an answer that kept it would report a backlog nothing works off."""
    detail = {"status": "ok", "pending_extract": 3, "extract_error": "pass_bound", "extracted": 2}
    fake.rows[(ORG, NS, "design-decks")] = _stored_native()
    fake.states["design-decks"] = {"state_value": "", "detail": json.dumps(detail)}
    on = _listed()["design-decks"].sync
    assert (on.pending_extract, on.extract_error, on.extracted) == (3, "pass_bound", 2)
    asyncio.run(app.handle_knowledge_source_update(_update(mine_decisions=False)))
    off = _listed()["design-decks"].sync
    # The wait and its reason go; what the last mining turn did stays.
    assert (off.pending_extract, off.extract_error, off.extracted) == (0, "", 2)
    # On again, the stored count shows until the next pass counts the documents again.
    asyncio.run(app.handle_knowledge_source_update(_update(mine_decisions=True)))
    assert _listed()["design-decks"].sync.pending_extract == 3


@pytest.mark.parametrize(
    ("flipped_during", "mined"),
    [("doc1", ["doc1"]), ("doc2", ["doc1", "doc2"])],
    ids=["before-the-next-read", "after-the-next-read"],
)
def test_a_switch_flipped_between_two_batches_mines_no_later_document(
    world: _World, flipped_during: str, mined: list[str]
) -> None:
    """The leg reads the registration again before each document. The switch goes off
    while one document is mined, in two orders against that read: before the next
    document's read, which then is not mined, and after it (the next document is already
    being mined and finishes), which stops the one after. A leg that read the switch
    once a pass mines all three in both orders."""

    def _flip(uri: str) -> ExtractReport:
        if uri == _uri(flipped_during):
            _switch(world, "decks", False)
        return ExtractReport(uri, False)

    world.mine_answer = _flip
    world.files = [_file(f"doc{i + 1}", DOCS, REVISIONS[i]) for i in range(3)]
    result = asyncio.run(source_sync.run_sync())
    assert _mined(world) == [_uri(d) for d in mined]
    assert (result.extracted, result.failed) == (len(mined), 0)
    # What was mined before the switch is settled, so turning it on mines only the rest.
    assert sorted(_detail(world)["mined"]) == sorted(_uri(d) for d in mined)
    asyncio.run(source_sync.run_sync())
    assert len(world.mined) == len(mined)
    _switch(world, "decks", True)
    asyncio.run(source_sync.run_sync())
    assert sorted(_mined(world)) == sorted(_uri(f"doc{i + 1}") for i in range(3))
