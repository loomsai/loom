from unittest.mock import AsyncMock

import pytest

from server.knowledge.store import documents
from server.memory.app import use_guidance as source
from server.memory.domain.use_guidance import guidance_for_row


@pytest.mark.asyncio
async def test_changed_source_requires_current_access_and_unambiguous_identity(monkeypatch):
    docs = AsyncMock(return_value={"public"})
    gate = AsyncMock(side_effect=lambda org, ns, **kw: ns == "team")
    monkeypatch.setattr(documents, "ordinary_live_source_uris", docs)
    monkeypatch.setattr(source, "row_in_scope", gate)
    rows = [
        {"tags": ["source-changed"], "source_resource_id": "knowledge:" + cite}
        for cite in [
            "team/public#intro",
            "hidden/doc#intro",
            "team/mirror#part",
            "team/a#b#part",
            "team/public",
        ]
    ]
    assert await source.guidance_source_states("org", rows) == [
        "changed",
        "unknown",
        "unknown",
        "unknown",
        "changed",
    ]
    docs.assert_awaited_once_with("org", "team", ["mirror", "public"])


@pytest.mark.asyncio
async def test_a_narrowed_caller_gets_recheck_source_for_a_readable_changed_source(monkeypatch):
    from server.identity.domain.read_scope import (
        ReadFilters,
        read_filters_bound,
        request_read_narrowed,
    )
    from tests.unit.principals import acting_as, principal

    gate = AsyncMock(return_value=True)
    monkeypatch.setattr(documents, "ordinary_live_source_uris", AsyncMock(return_value={"doc"}))
    monkeypatch.setattr(source, "row_in_scope", gate)
    row = {"tags": ["source-changed"], "source_resource_id": "knowledge:team/doc#intro"}
    auth = principal("viewer", org="org", namespaces=("team",))
    with acting_as(auth), read_filters_bound(auth, ReadFilters("own_user", "u1", None)):
        assert request_read_narrowed(auth)
        [state] = await source.guidance_source_states("org", [row])
    assert state == "changed"
    assert gate.await_args.args[:2] == ("org", "team")
    guidance = guidance_for_row(
        {"status": "active"}, source_state=state, code_state="not_applicable"
    )
    assert guidance.next_step == "recheck_source"


@pytest.mark.asyncio
async def test_a_source_read_that_fails_is_named_in_degraded(monkeypatch):
    """The change marker of a source that cannot be read stays unshown, and the answer
    names that its guidance is less certain."""
    from server.observability import degradations

    monkeypatch.setattr(
        documents, "ordinary_live_source_uris", AsyncMock(side_effect=OSError("store down"))
    )
    monkeypatch.setattr(source, "row_in_scope", AsyncMock(return_value=True))
    row = {"tags": ["source-changed"], "source_resource_id": "knowledge:team/doc#intro"}
    degradations.begin()
    assert await source.guidance_source_states("org", [row]) == ["unknown"]
    assert degradations.current() == ["use_guidance: source_state_unknown (OSError)"]


def test_noncanonical_procedure_keeps_unknown_status():
    row = {"memory_type": "procedural", "value": '{"run_stats": "invalid"}'}
    assert source.procedure_status_for_row(row) == "unknown"


KEPT = "00000000-0000-0000-0000-0000000000a1"
OTHER = "00000000-0000-0000-0000-0000000000a2"


@pytest.mark.parametrize(
    "shape",
    [
        # a search hit (`_GUIDANCE_COLUMNS`), a for_file row and a stack row
        {"tags": ["decision"], "status": "active", "version": 3},
        {"tags": [], "memory_type": "decision", "files": ["a.py"]},
        {"tags": ["decision"], "agent": "loom-decisions"},
    ],
    ids=["search", "for_file", "stack"],
)
@pytest.mark.asyncio
async def test_a_decision_kept_after_its_document_left_reads_source_missing(monkeypatch, shape):
    from server.memory.store import decision_sources

    kept = AsyncMock(return_value={KEPT})
    monkeypatch.setattr(decision_sources, "kept_ids", kept)
    rows = [
        shape | {"memory_id": KEPT, "source_resource_id": "knowledge:docs/a.md#Intro"},
        shape | {"memory_id": OTHER, "source_resource_id": "knowledge:docs/b.md#Intro"},
        shape | {"memory_id": OTHER, "source_resource_id": "repo:x"},
    ]
    assert await source.guidance_source_states("org", rows) == ["missing", "unknown", "unknown"]
    kept.assert_awaited_once_with("org", [KEPT, OTHER])
    guidance = guidance_for_row(
        {"status": "active"}, source_state="missing", code_state="not_applicable"
    )
    assert guidance.next_step == "recheck_source"


@pytest.mark.asyncio
async def test_an_unread_lineage_leaves_the_states_and_is_named_in_degraded(monkeypatch):
    from server.memory.store import decision_sources
    from server.observability import degradations

    monkeypatch.setattr(decision_sources, "kept_ids", AsyncMock(side_effect=OSError("down")))
    row = {"memory_id": KEPT, "source_resource_id": "knowledge:docs/a.md#Intro"}
    degradations.begin()
    assert await source.guidance_source_states("org", [row]) == ["unknown"]
    assert degradations.current() == ["use_guidance: lineage_unread (OSError)"]


@pytest.mark.asyncio
async def test_rows_citing_no_document_read_no_lineage(monkeypatch):
    from server.memory.store import decision_sources

    kept = AsyncMock(return_value=set())
    monkeypatch.setattr(decision_sources, "kept_ids", kept)
    rows = [{"memory_id": KEPT, "source_resource_id": ""}, {"source_resource_id": "knowledge:a#b"}]
    assert await source.guidance_source_states("org", rows) == ["unknown", "unknown"]
    kept.assert_not_awaited()
