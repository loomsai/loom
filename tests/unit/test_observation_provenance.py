"""Rows the observe-extract worker derives from tool
observations carry `observed` provenance, and contrast reflections `derived`,
instead of the `asserted` a worker's memory.set stamped by default; facts extracted
from a request that declares a downgrade (`imported`) carry it, once the deployment
takes the field."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError as PydanticValidationError

from server.core.errors import ValidationError
from server.llm.client import LLMResult
from server.memory.api.models_bulk import MemorySetFromMessagesInput
from server.memory.app.trajectory_notes import HINT_SOURCE_TRACE
from server.memory.domain.provenance import class_from_trace, source_class_for
from server.memory.domain.transcript_rows import EVENT_SOURCE_TRACE


def test_step_events_and_hints_are_observed() -> None:
    assert class_from_trace(f"{EVENT_SOURCE_TRACE}:obs:a>obs:b") == "observed"
    assert class_from_trace(HINT_SOURCE_TRACE) == "observed"
    assert source_class_for(default="asserted", source_trace=HINT_SOURCE_TRACE) == "observed"


def test_contrast_reflections_are_derived() -> None:
    trace = "contrast:74b641a8-a0fd-4d85-b988-824d087620bb<06f05f17-ee9b-47a4"
    assert source_class_for(default="asserted", source_trace=trace) == "derived"


def test_other_traces_keep_their_class() -> None:
    assert class_from_trace("observe.record") == "observed"
    assert class_from_trace("pipeline:set_from_messages|prompt=x") == "extracted"
    assert source_class_for(default="asserted", source_trace="") == "asserted"
    assert source_class_for(default="asserted", source_trace="some:other") == "asserted"


def _set_from_messages_input(**kw: Any) -> MemorySetFromMessagesInput:
    body = {"org": "o", "namespace": "n", "agent": "a", "messages": [{"content": "hi"}]}
    return MemorySetFromMessagesInput(**(body | kw))


@pytest.fixture(autouse=True)
def _recording(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every namespace records conversations unless a test says otherwise."""
    import server.knowledge.app.conversations as conversations

    monkeypatch.setattr(conversations, "namespace_recording_enabled", AsyncMock(return_value=True))


def test_set_from_messages_takes_only_a_downgrade() -> None:
    assert _set_from_messages_input(source_class="imported").source_class == "imported"
    with pytest.raises(PydanticValidationError):
        _set_from_messages_input(source_class="asserted")


class _Extractor:
    """The extraction model: one fact, cited to the user's turn."""

    provider = "fake"
    model = "fake-extractor"

    async def complete(self, system: str, user: str, *args: Any, **kw: Any) -> LLMResult:
        text = (
            '{"facts": [{"key": "cache_key_scheme", "value": "The cache key hashes org and '
            'namespace.", "source_message_indices": [0]}]}'
        )
        return LLMResult(text=text, tokens_in=1, tokens_out=1, provider="fake", model="m")


@pytest.mark.asyncio
async def test_a_declared_downgrade_reaches_every_extracted_fact(
    monkeypatch: pytest.MonkeyPatch, settings_override: Any
) -> None:
    """Through the handler, the write step and memory.bulk_set to the inserted
    loom.memory row. Fails when memory.set_from_messages with `source_class: imported`
    (an imported transcript) stores its facts `extracted`, the class their trace
    implies; without the field they stay `extracted`."""
    import server.identity.app.namespace_ontology as ont
    import server.memory.app.extract.handler as mx
    import server.memory.app.pipeline as pipe
    from server.memory.app.extract import client as extract_client
    from server.memory.app.extract import extract as extract_mod
    from tests.unit.bulk_stubs import BatchEmbedder, StubCH, no_delete_in_flight, wire_stubs
    from tests.unit.switch_state import policies_read_now

    async def nothing(*a: Any, **k: Any) -> Any:
        return 0

    async def no_evidence(*a: Any, **k: Any) -> list[str]:
        return []

    async def cold(org: str, ns: str) -> dict[str, Any]:
        return {}

    async def no_conflict_policy(state: Any) -> bool:
        return False

    async def no_backfill(facts: Any, *, client: Any) -> Any:
        return facts, None, 0

    ch = StubCH()
    wire_stubs(monkeypatch, ch, BatchEmbedder(), [])
    no_delete_in_flight(monkeypatch)
    monkeypatch.setattr("server.memory.store.refusals.check_intake", AsyncMock())
    monkeypatch.setattr(extract_client, "get_llm_client", _Extractor)
    monkeypatch.setattr(extract_mod, "_backfill_relations", no_backfill)
    monkeypatch.setattr(pipe, "_newest_wins", no_conflict_policy)
    monkeypatch.setattr(mx, "_write_source_evidence", no_evidence)
    monkeypatch.setattr(mx, "_link_written_memories_to_evidence", nothing)
    monkeypatch.setattr(mx, "write_memory_chunks", nothing)
    monkeypatch.setattr(mx, "_write_session_summary", nothing)
    monkeypatch.setattr(ont, "load_namespace_ontology", cold)
    settings_override(
        memory_extract_declared_source_class=True,
        memory_extract_coverage_sweep_auto_min_statements=0,
        memory_extract_coverage_sweep_auto_min_uncovered=0,
    )
    policies_read_now({})
    steps = [{"step_id": "loom.llm_extract"}, {"step_id": "loom.bulk_write"}]
    said = [{"role": "user", "content": "Our cache key hashes the org and the namespace."}]
    for declared, stored in (("imported", "imported"), (None, "extracted")):
        ch.insert_calls.clear()
        await mx.handle_memory_set_from_messages(
            _set_from_messages_input(
                messages=said,
                session_id="s",
                extra_tags=["import-batch:imp_0123456789abcdef"],
                pipeline_steps=steps,
                source_class=declared,
            )
        )
        [row] = ch.rows_for("loom.memory")
        assert (row["memory_key"], row["source_class"]) == ("cache_key_scheme", stored)
        assert "import-batch:imp_0123456789abcdef" in row["tags"]


@pytest.mark.asyncio
async def test_a_declared_downgrade_waits_for_the_setting(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a request that declares a class is served while the setting is off (a
    build without the field would store its facts `extracted`), or when the replay of a
    payload queued while the setting was on is refused after it was turned off."""
    from server.memory.app.extract import handler
    from server.settings import settings

    ran: list[str | None] = []

    async def extract(input: Any, rule_agent: str, learnings_on: bool) -> Any:
        ran.append(input.source_class)
        return handler.MemorySetFromMessagesOutput()

    monkeypatch.setattr(handler, "_set_from_messages", extract)
    monkeypatch.setattr(handler, "request_rule_agent", lambda agent: agent)
    imported = _set_from_messages_input(source_class="imported")

    monkeypatch.setattr(settings, "memory_extract_declared_source_class", False)
    with pytest.raises(ValidationError, match="memory_extract_declared_source_class") as refused:
        await handler.handle_memory_set_from_messages(imported)
    assert refused.value.to_detail()["reason"] == "declared_source_class_off"
    await handler.handle_memory_set_from_messages(_set_from_messages_input())
    await handler.handle_memory_set_from_messages(imported, rule_agent="", replayed=True)
    assert ran == [None, "imported"]

    monkeypatch.setattr(settings, "memory_extract_declared_source_class", True)
    await handler.handle_memory_set_from_messages(imported)
    assert ran == [None, "imported", "imported"]


@pytest.mark.asyncio
async def test_a_declared_request_extracts_no_turn_removed_from_its_thread(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a request that declares a class extracts, or queues, a message whose
    msg_id names a turn removed from the session's thread under its agent: an importer
    reads such a turn as one not stored yet and sends it again on every later run. The
    filter runs on a replay too, and never for a request that declares no class."""
    import server.knowledge.app.conversations as conversations
    from server.memory.app.extract import handler
    from server.settings import settings

    asked: list[tuple[str, ...]] = []
    ran: list[tuple[list[str], list[str]]] = []

    async def removed(org: str, ns: str, agent: str, thread: str, ids: list[str]) -> set[str]:
        asked.append((org, ns, agent, thread, *ids))
        return {"m1", "c1", "m3"}

    async def extract(input: Any, rule_agent: str, learnings_on: bool) -> Any:
        ran.append(([m.msg_id for m in input.messages], [m.msg_id for m in input.last_messages]))
        return handler.MemorySetFromMessagesOutput(deferred=True, queue_id="q")

    monkeypatch.setattr(conversations, "removed_turns", removed)
    monkeypatch.setattr(handler, "_set_from_messages", extract)
    monkeypatch.setattr(handler, "request_rule_agent", lambda agent: agent)
    monkeypatch.setattr(settings, "memory_extract_declared_source_class", True)

    def turns(*ids: str) -> list[dict[str, str]]:
        return [{"content": f"turn {i}", "msg_id": i} for i in ids]

    mixed = _set_from_messages_input(
        session_id="s",
        source_class="imported",
        messages=turns("m1", "m2"),
        last_messages=turns("c1", "c2"),
    )
    out = await handler.handle_memory_set_from_messages(mixed)
    assert (out.deferred, ran) == (True, [(["m2"], ["c2"])])
    assert asked == [("o", "n", "a", "s", "m1", "m2", "c1", "c2")]

    gone = _set_from_messages_input(
        session_id="s", source_class="imported", messages=turns("m1", "m3")
    )
    for replayed in (False, True):
        out = await handler.handle_memory_set_from_messages(gone, rule_agent="", replayed=replayed)
        assert (out.deferred, out.queue_id, out.written) == (False, "", [])
    assert len(ran) == 1

    asked.clear()
    undeclared = _set_from_messages_input(session_id="s", messages=turns("m1", "m2"))
    await handler.handle_memory_set_from_messages(undeclared)
    no_session = _set_from_messages_input(source_class="imported", messages=turns("m1", "m2"))
    await handler.handle_memory_set_from_messages(no_session)
    assert asked == [] and ran[1:] == [(["m1", "m2"], []), (["m1", "m2"], [])]


@pytest.mark.asyncio
async def test_an_imported_request_is_refused_while_its_namespace_does_not_record(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when a request that declares `imported` is extracted or queued, or answered
    without an error, while its namespace does not record conversations: the importer
    must stop before it writes the window's turns, or a window whose turns are then
    stored (recording back on) is never extracted, and one whose turns are refused is
    extracted again by the next run. A replay still runs (its window's turns may be
    stored). A request that declares another class (no turns follow it) or none, such
    as a plugin's capture, does not read the switch."""
    import server.knowledge.app.conversations as conversations
    from server.memory.app.extract import handler
    from server.settings import settings

    ran: list[str | None] = []

    async def extract(input: Any, rule_agent: str, learnings_on: bool) -> Any:
        ran.append(input.source_class)
        return handler.MemorySetFromMessagesOutput(deferred=True, queue_id="q")

    recording = AsyncMock(return_value=False)
    monkeypatch.setattr(conversations, "namespace_recording_enabled", recording)
    monkeypatch.setattr(handler, "_set_from_messages", extract)
    monkeypatch.setattr(handler, "request_rule_agent", lambda agent: agent)
    monkeypatch.setattr(settings, "memory_extract_declared_source_class", True)
    imported = _set_from_messages_input(source_class="imported")

    with pytest.raises(ValidationError, match="conversation.set_logging") as refused:
        await handler.handle_memory_set_from_messages(imported)
    assert refused.value.to_detail()["reason"] == "logging_disabled" and ran == []
    recording.assert_awaited_once_with("o", "n")

    await handler.handle_memory_set_from_messages(imported, rule_agent="", replayed=True)
    external = _set_from_messages_input(source_class="external")
    await handler.handle_memory_set_from_messages(external)
    await handler.handle_memory_set_from_messages(_set_from_messages_input())
    assert ran == ["imported", "external", None] and recording.await_count == 1


@pytest.mark.asyncio
async def test_the_removed_turn_read_answers_for_the_callers_own_turns_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the tombstone read behind a declared request counts a turn another
    writer removed from the thread: msg ids are hashes of a turn's text, and a request
    left with no message answers without a queue id, so any writer in the namespace
    could confirm guessed text in a turn another person imported and then undid."""
    import server.knowledge.app.conversations as conversations

    me = ("human:a@x.io", "process:a-token")
    tombstones = [
        {"msg_id": "m1", "writer": "human:b@x.io"},
        {"msg_id": "m2", "writer": me[1]},
    ]
    reads: list[dict[str, Any]] = []

    class _CH:
        async def query_all(self, sql: str, params: dict[str, Any], **_: Any) -> Any:
            assert "AND writer IN {writers:Array(String)}" in sql
            reads.append(params)
            return [
                {"msg_id": r["msg_id"]}
                for r in tombstones
                if r["msg_id"] in params["mids"] and r["writer"] in params["writers"]
            ]

    writers: tuple[str, ...] = me

    async def writer_list(org: str, owner: str) -> tuple[str, ...]:
        assert (org, owner) == ("o", me[0])
        return writers

    monkeypatch.setattr("server.core.ch.get_client", lambda: _CH())
    monkeypatch.setattr(conversations, "session_owner", lambda: me[0])
    monkeypatch.setattr(conversations, "my_writer_list", writer_list)
    assert await conversations.removed_turns("o", "n", "a", "s", ["m1", "m2", "m3"]) == {"m2"}
    assert reads[0]["writers"] == sorted(me)
    writers = ()
    assert await conversations.removed_turns("o", "n", "a", "s", ["m1", "m2"]) == set()
    assert len(reads) == 1  # no writer: nothing is read
