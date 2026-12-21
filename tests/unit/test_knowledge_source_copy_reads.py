"""A document source's turn reads its stored copies at most once. A full listing reads
every copy, and retirement finds what is absent in that read and the room comes from it;
an incremental listing reads the copies at its listed addresses alone, and counts the
source's documents once, when a new item first needs room. The document bound has no
ceiling of its own, and an override an older build cannot read waits for the fleet."""

from __future__ import annotations

import asyncio
from typing import Any

import pydantic
import pytest

from server.core import instances, source_context
from server.core import runtime_overrides as ro
from server.core import settings_overrides as so
from server.core.ch import query_settings
from server.core.errors import PreconditionFailedError
from server.insights.app import setting_gates, settings_changes
from server.knowledge.app import source_sync, writes
from server.knowledge.domain.assigned_source import AssignedSourceConfig
from server.knowledge.domain.sources import DOCUMENTS_BEFORE_GATE, MAX_DOCUMENTS_MIGRATION
from server.settings import MAX_DOCUMENTS_SETTING, Settings, settings
from tests.unit.hold_deferral_fakes import run
from tests.unit.test_knowledge_source_sync import (
    DOCS,
    _ask,
    _file,
    _request_worker,
    _uri,
    _World,
)
from tests.unit.test_knowledge_source_sync import world as world  # the fixture

_COPY_READS = ("every_copy", "revisions_at", "source_revisions", "count_documents")


@pytest.fixture
def reads(world: _World, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, Any]]:
    """Each read of the stored copies a turn makes: the function, and what it was asked
    for (the pictures of a read of every copy, the addresses of a keyed one)."""
    calls: list[tuple[str, Any]] = []

    def recorded(name: str) -> Any:
        real = getattr(world, name)

        async def read(*a: Any, **kw: Any) -> Any:
            asked = sorted(a[3]) if name == "revisions_at" else kw.get("pictures")
            calls.append((name, asked))
            return await real(*a, **kw)

        return read

    for name in _COPY_READS:
        monkeypatch.setattr(source_sync.store, name, recorded(name))

    async def no_extraction(*a: Any, **kw: Any) -> None:
        return None  # the extraction leg reads its own copies after the turns

    monkeypatch.setattr(source_sync, "_extract_pending", no_extraction)
    return calls


def _files(*revisions: tuple[str, str]) -> list[dict[str, Any]]:
    return [_file(file_id, DOCS, f"2026-01-0{day}T00:00:00.000Z") for file_id, day in revisions]


def test_a_full_turn_reads_every_copy_once(
    world: _World, reads: list[tuple[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    world.files = _files(("doc1", "1"), ("doc2", "2"), ("doc3", "3"))
    asyncio.run(source_sync.run_sync())
    reads.clear()
    turns: list[source_sync.TurnResult | None] = []
    real = source_sync._sync_one

    async def sync_one(*a: Any, **kw: Any) -> source_sync.TurnResult | None:
        turns.append(await real(*a, **kw))
        return turns[-1]

    monkeypatch.setattr(source_sync, "_sync_one", sync_one)
    world.files = world.files[:2]  # doc3 left the folder
    result = asyncio.run(source_sync.run_sync(full=True))
    # One read, with the pictures a full listing asks for; retirement finds doc3 absent
    # in it and the room comes from it, so nothing is read or counted again.
    assert reads == [("every_copy", True)]
    assert result.removed == 1 and sorted(world.docs) == [_uri("doc1"), _uri("doc2")]
    # The pass holds a turn's result through the next turn, but not the copies it read.
    assert [t.copies for t in turns if t is not None] == [None]


@pytest.mark.parametrize("worker", [source_sync.WORKER, source_sync.REQUEST_WORKER])
def test_a_turn_s_copy_read_is_sent_naming_its_turn_of_its_source(
    world: _World,
    reads: list[tuple[str, Any]],
    request_markers: Any,
    monkeypatch: pytest.MonkeyPatch,
    worker: str,
) -> None:
    """The `log_comment` its statements are sent with names the turn, whose ledger row
    names the source, so `system.query_log` gives the rows each source's turn read: a
    prompt turn's marker names no source id, so its turn takes the one its start read."""
    comments: list[tuple[str, source_context.SourceTurn | None]] = []
    for name in ("every_copy", "revisions_at"):
        real = getattr(source_sync.store, name)

        async def read(*a: Any, _real: Any = real, **kw: Any) -> Any:
            comments.append((query_settings()["log_comment"], source_context.current()))
            return await _real(*a, **kw)

        monkeypatch.setattr(source_sync.store, name, read)
    world.files = _files(("doc1", "1"))
    if worker == source_sync.REQUEST_WORKER:
        prompt_pass = _request_worker(world, monkeypatch)
        _ask(world, request_markers)
        assert prompt_pass().synced == 1
    else:
        asyncio.run(source_sync.run_sync(full=True))
    [(comment, turn)] = comments
    assert turn is not None and turn.source_id == world.sources[0].source_id
    assert comment == f"worker.{worker}.turn {turn.turn_id}"


@pytest.fixture
def deletes(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The address of each `knowledge.delete` a turn sends."""
    sent: list[str] = []
    real = writes.handle_knowledge_delete

    async def delete(inp: Any, **kw: Any) -> Any:
        sent.append(inp.source_uri)
        return await real(inp, **kw)

    monkeypatch.setattr(writes, "handle_knowledge_delete", delete)
    return sent


def test_a_full_turn_retires_an_item_s_old_address_once(
    world: _World, reads: list[tuple[str, Any]], deletes: list[str]
) -> None:
    """The turn's read predates its writes: the address an item moved away from, retired
    right after the write, is not retired again as absent from the listing."""
    world.files = _files(("doc1", "1"))
    asyncio.run(source_sync.run_sync())
    moved = "https://docs.example.com/document/d/doc1/view"
    world.files = [_file("doc1", DOCS, "2026-01-02T00:00:00.000Z", webViewLink=moved)]
    result = asyncio.run(source_sync.run_sync(full=True))
    assert deletes == [_uri("doc1")] and result.removed == 1 and list(world.docs) == [moved]


def test_a_full_turn_keeps_the_copy_it_wrote_at_an_address_another_item_left(
    world: _World, reads: list[tuple[str, Any]], deletes: list[str]
) -> None:
    """The turn read the address as the gone item's copy; once a new item's copy is
    written there, the gone item's retirement must not delete it."""
    shared = "https://docs.example.com/document/d/shared/view"
    world.files = [_file("doc1", DOCS, "2026-01-01T00:00:00.000Z", webViewLink=shared)]
    asyncio.run(source_sync.run_sync())
    world.files = [_file("doc2", DOCS, "2026-01-02T00:00:00.000Z", webViewLink=shared)]
    result = asyncio.run(source_sync.run_sync(full=True))
    assert deletes == [] and result.removed == 0
    assert world.docs[shared]["metadata"]["ingested_from"] == "doc2"


def test_an_incremental_turn_reads_its_listed_addresses_alone(
    world: _World, reads: list[tuple[str, Any]]
) -> None:
    world.files = _files(("doc1", "1"), ("doc2", "2"))
    asyncio.run(source_sync.run_sync())
    reads.clear()
    # doc1 changed, doc3 and doc4 are new: the listing names those three alone.
    world.files = _files(("doc1", "5"), ("doc2", "2"), ("doc3", "6"), ("doc4", "7"))
    asyncio.run(source_sync.run_sync())
    listed = sorted(_uri(f) for f in ("doc1", "doc3", "doc4"))
    # The room is counted once, when the first new item needs it.
    assert reads == [("revisions_at", listed), ("count_documents", None)]
    assert len(world.docs) == 4


def test_an_incremental_turn_with_no_new_item_counts_nothing(
    world: _World, reads: list[tuple[str, Any]]
) -> None:
    world.files = _files(("doc1", "1"), ("doc2", "2"))
    asyncio.run(source_sync.run_sync())
    reads.clear()
    world.files = _files(("doc1", "5"), ("doc2", "2"))
    asyncio.run(source_sync.run_sync())
    assert reads == [("revisions_at", [_uri("doc1")])]


def test_an_incremental_turn_at_the_bound_updates_and_holds_back_new_items(
    world: _World, reads: list[tuple[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    world.files = _files(("doc1", "1"), ("doc2", "2"))
    asyncio.run(source_sync.run_sync())
    reads.clear()
    monkeypatch.setattr(settings, "knowledge_source_max_documents", 2)
    world.files = _files(("doc1", "5"), ("doc2", "2"), ("doc3", "6"), ("doc4", "7"))
    asyncio.run(source_sync.run_sync())
    assert [name for name, _ in reads] == ["revisions_at", "count_documents"]
    assert sorted(world.docs) == [_uri("doc1"), _uri("doc2")]
    assert world.docs[_uri("doc1")]["metadata"]["source_revision"] == "2026-01-05T00:00:00.000Z"


def test_retire_absent_without_the_turn_s_copies_refuses(world: _World) -> None:
    """A keyed read cannot say what is absent: retirement refuses before any lookup."""
    world.docs[_uri("doc1")] = {"actor": "x", "tags": [], "metadata": {}}

    async def gone(file_id: str) -> bool:
        raise AssertionError("no lookup")

    turn = source_sync.TurnResult()
    with pytest.raises(RuntimeError, match="read of every copy"):
        asyncio.run(source_sync.retire_absent(world.sources[0], {}, gone, run(), turn))
    assert list(world.docs) == [_uri("doc1")] and turn.removed == 0


_ASSIGNMENT = {
    "version": 1,
    "reader": "pages",
    "ref": "notes-1",
    "generation": 1,
    "profile_digest": "ab" * 32,
    "selection": "selected",
    "changed_since": False,
    "paused": False,
}


def test_the_document_bound_has_no_ceiling() -> None:
    loaded = Settings(_env_file=None, knowledge_source_max_documents=10_000_000)  # type: ignore[call-arg]
    assert loaded.knowledge_source_max_documents == 10_000_000
    assert Settings.model_fields[MAX_DOCUMENTS_SETTING].default == 500_000
    assigned = AssignedSourceConfig(**_ASSIGNMENT, max_documents=10_000_000)
    assert assigned.max_documents == 10_000_000
    with pytest.raises(pydantic.ValidationError):
        AssignedSourceConfig(**_ASSIGNMENT, max_documents=0)


@pytest.fixture
def stored(monkeypatch: pytest.MonkeyPatch) -> dict[tuple[str, ...], Any]:
    """The stored overrides, and this process's view of them, reset for the test."""
    rows: dict[tuple[str, ...], Any] = {}

    async def put(
        kind: str, key: tuple[str, ...], value: Any, *, ch: Any = None, default: Any = None
    ) -> None:
        rows[key] = value

    async def clear(
        kind: str, key: tuple[str, ...], *, ch: Any = None, default: Any = None
    ) -> None:
        rows.pop(key, None)

    async def load(*, ch: Any = None) -> ro.Snapshot:
        return {so.KIND: dict(rows)}

    for name in ("_applied", "_started_with", "_assigned"):
        monkeypatch.setattr(so, name, {})
    for name in ("_derived", "_warned"):
        monkeypatch.setattr(so, name, set())
    monkeypatch.setattr(ro, "put", put)
    monkeypatch.setattr(ro, "clear", clear)
    monkeypatch.setattr(ro, "load", load)
    monkeypatch.setattr(settings, MAX_DOCUMENTS_SETTING, settings.knowledge_source_max_documents)
    return rows


@pytest.mark.parametrize("fleet", ["behind", "unread"])
async def test_a_document_bound_override_waits_for_the_fleet(
    stored: dict[tuple[str, ...], Any], monkeypatch: pytest.MonkeyPatch, fleet: str
) -> None:
    audited: list[str] = []
    asked: list[bool] = []
    live = [{"schema_version": MAX_DOCUMENTS_MIGRATION - 1}]

    async def read_live(ch: Any, **_: Any) -> list[dict[str, Any]]:
        asked.append(True)
        if fleet == "unread":
            raise ConnectionError("no beat read")
        return live

    async def emit(event: str, **_: Any) -> str:
        audited.append(event)
        return ""

    async def no_advice(*a: Any, **kw: Any) -> list[dict[str, Any]]:
        return []

    monkeypatch.setattr(instances, "read_live", read_live)
    monkeypatch.setattr(setting_gates, "get_client", lambda: None)
    monkeypatch.setattr("server.observability.audit.emit", emit)
    monkeypatch.setattr("server.knowledge.app.copy_bounds.advise", no_advice)
    above = str(DOCUMENTS_BEFORE_GATE + 1)
    with pytest.raises(PreconditionFailedError) as refused:
        await settings_changes.change(MAX_DOCUMENTS_SETTING, above, actor="cli:ops")
    body = refused.value.to_detail()
    assert (refused.value.status_code, body["reason"], body["setting"]) == (
        409,
        "fleet_not_ready",
        MAX_DOCUMENTS_SETTING,
    )
    assert stored == {} and audited == []
    # The previous release's bound, and a clear, which stores no value, are taken without
    # a read of the fleet.
    await settings_changes.change(
        MAX_DOCUMENTS_SETTING, str(DOCUMENTS_BEFORE_GATE), actor="cli:ops"
    )
    assert stored == {(MAX_DOCUMENTS_SETTING,): DOCUMENTS_BEFORE_GATE}
    await settings_changes.change(MAX_DOCUMENTS_SETTING, clear=True, actor="cli:ops")
    assert stored == {} and len(audited) == 2 and len(asked) == 1
    if fleet == "behind":
        live[0]["schema_version"] = MAX_DOCUMENTS_MIGRATION
        await settings_changes.change(MAX_DOCUMENTS_SETTING, "10000000", actor="cli:ops")
        assert stored == {(MAX_DOCUMENTS_SETTING,): 10_000_000}
        assert settings.knowledge_source_max_documents == 10_000_000
