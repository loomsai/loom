"""Write-side event dating: triples inherit the fact's temporal_anchor,
and the schema-mode (point-extraction) path stamps valid_at from the
conversation's observation_date.

CH-free: stub clients capture inserts/queries.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any
from unittest.mock import AsyncMock

import pytest

from server.memory.api.models_bulk import MemoryBulkSetInput, _BulkSetEntry, _BulkSetResult


class _StubCH:
    """Captures inserts; query_all returns nothing (repair leg no-op)."""

    def __init__(self) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]], dict[str, Any]]] = []

    async def query_all(self, sql, params=None):
        return []

    async def insert(self, table, rows, settings=None):
        self.inserts.append((table, rows, settings or {}))


def _bulk_input(**entry_kwargs) -> MemoryBulkSetInput:
    return MemoryBulkSetInput(
        org="dev",
        namespace="ns",
        agent="a",
        user_id="alice",
        session_id="s1",
        entries=[
            _BulkSetEntry(
                memory_key="k1",
                value="v",
                relations=[("user", "visited", "golden gate park")],
                **entry_kwargs,
            )
        ],
    )


async def _written_triples(inp: MemoryBulkSetInput) -> list[dict[str, Any]]:
    from server.memory.app.projections import write_entity_triples

    ch = _StubCH()
    await write_entity_triples(inp, [_BulkSetResult(memory_key="k1", version=0)], ch=ch)
    by_table = {t: rows for t, rows, _ in ch.inserts}
    return by_table.get("loom.entity_triples", [])


@pytest.mark.asyncio
async def test_triple_valid_from_falls_back_to_temporal_anchor() -> None:
    triples = await _written_triples(_bulk_input(temporal_anchor="2023-05-07"))
    assert len(triples) == 1
    assert triples[0]["valid_from"] == datetime(2023, 5, 7)


@pytest.mark.asyncio
async def test_triple_valid_from_prefers_valid_at_over_anchor() -> None:
    triples = await _written_triples(
        _bulk_input(valid_at=datetime(2023, 1, 1), temporal_anchor="2023-05-07")
    )
    assert triples[0]["valid_from"] == datetime(2023, 1, 1)


@pytest.mark.asyncio
async def test_triple_valid_from_null_when_undated() -> None:
    triples = await _written_triples(_bulk_input())
    assert triples[0]["valid_from"] is None


@pytest.mark.asyncio
async def test_triple_of_a_fact_that_ended_keeps_no_start() -> None:
    """The anchor of a fact said to have ended on a date is that date: the triple keeps
    no start rather than a window from the end to the end, which no world time is
    inside. An anchor before the end and a stated start are kept."""
    ended = await _written_triples(
        _bulk_input(temporal_anchor="2026-03-01", valid_to=datetime(2026, 3, 1))
    )
    assert (ended[0]["valid_from"], ended[0]["valid_to"]) == (None, datetime(2026, 3, 1))
    bounded = await _written_triples(
        _bulk_input(temporal_anchor="2026-01-01", valid_to=datetime(2026, 3, 1))
    )
    assert bounded[0]["valid_from"] == datetime(2026, 1, 1)
    stated = await _written_triples(
        _bulk_input(valid_at=datetime(2026, 3, 1), valid_to=datetime(2026, 3, 1))
    )
    assert stated[0]["valid_from"] == datetime(2026, 3, 1)


@pytest.mark.asyncio
async def test_extracted_fact_that_ended_before_it_was_said_keeps_no_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The extractor leaves `valid_at` empty when the text gives no start, and the
    fallbacks (the anchor of the change, the observation date) fall on or after the
    end of a fact that ended before it was said: the row keeps no start. A start the
    extractor stated on a later day than the end gives way to them in the same way. A
    fact that ends after its fallback start keeps it, as does a start the extractor
    stated on or before the end's day, and a foresight row, whose end is not one the
    text stated."""
    from server.memory.app import bulk_set as bulk_set_mod
    from server.memory.app.pipeline import _step_bulk_write
    from server.memory.app.pipeline_state import WorkflowState

    captured: list[MemoryBulkSetInput] = []

    async def _capture(bulk_input: MemoryBulkSetInput, **_kw: Any) -> Any:
        captured.append(bulk_input)

        class _Out:
            written: list[Any] = []
            skipped_blacklisted: list[Any] = []

        return _Out()

    monkeypatch.setattr(bulk_set_mod, "handle_memory_bulk_set", _capture)
    state = WorkflowState(
        org="dev",
        namespace="ns",
        agent="a",
        observation_date="2026-12-12",
        extracted_facts=[
            {
                "key": "k1",
                "value": "Payments-api depended on ledger-db until 2026-03-01.",
                "temporal_anchor": "2026-03-01T00:00:00",
                "valid_to": "2026-03-01",
            },
            {
                "key": "k2",
                "value": "Checkout-api depended on rates-cache until 2026-03-01.",
                "valid_to": "2026-03-01",
            },
            {
                "key": "k3",
                "value": "The freeze lasts until 2027-01-31.",
                "temporal_anchor": "2026-12-01T00:00:00",
                "valid_to": "2027-01-31",
            },
            {
                "key": "k4",
                "value": "Staging is being rebuilt until tonight.",
                "foresight": {"until": "2026-12-12", "duration_days": None},
            },
            {
                "key": "k5",
                "value": "The office was closed on 2026-03-01.",
                "valid_at": "2026-03-01",
                "valid_to": "2026-03-01",
            },
            {
                "key": "k6",
                "value": "Billing ran on the old ledger from 2026-02-01 until 2026-06-01.",
                "temporal_anchor": "2026-02-01T00:00:00",
                "valid_to": "2026-06-01",
            },
            {
                "key": "k7",
                "value": "User left Acme on 2026-03-01.",
                "valid_at": "2026-12-12",
                "valid_to": "2026-03-01",
            },
            {
                "key": "k8",
                "value": "Billing ran on the old ledger from 2026-02-01 until 2026-06-01.",
                "valid_at": "2026-12-12",
                "temporal_anchor": "2026-02-01T00:00:00",
                "valid_to": "2026-06-01",
            },
            {
                "key": "k9",
                "value": "The office was closed on 2026-03-01 from 09:00.",
                "valid_at": "2026-03-01T09:00:00",
                "valid_to": "2026-03-01",
            },
        ],
    )
    await _step_bulk_write(state, {})
    windows = {e.memory_key: (e.valid_at, e.valid_to) for e in captured[0].entries}
    assert windows["k1"] == (None, datetime(2026, 3, 1))
    assert windows["k2"] == (None, datetime(2026, 3, 1))
    assert windows["k3"] == (datetime(2026, 12, 1), datetime(2027, 1, 31))
    # A foresight end is not a stated end: the row keeps its start, as before.
    assert windows["k4"][0] == datetime(2026, 12, 12)
    # A start the extractor stated on the end's day stays, at any time of that day: the
    # row then holds at no time, where without it the row would hold at every date
    # before its end. One on a later day gives way to a stand-in before the end, or none.
    assert windows["k5"] == (datetime(2026, 3, 1), datetime(2026, 3, 1))
    assert windows["k9"] == (datetime(2026, 3, 1, 9), datetime(2026, 3, 1))
    assert windows["k7"] == (None, datetime(2026, 3, 1))
    assert windows["k8"] == (datetime(2026, 2, 1), datetime(2026, 6, 1))
    # The call's default on or after the end gives way to the anchor before it.
    state.valid_at = datetime(2026, 12, 1)
    captured.clear()
    await _step_bulk_write(state, {})
    windows = {e.memory_key: (e.valid_at, e.valid_to) for e in captured[0].entries}
    assert windows["k2"] == (None, datetime(2026, 3, 1))
    assert windows["k6"] == (datetime(2026, 2, 1), datetime(2026, 6, 1))


# ----------------------------------------------------------------------
# Schema-mode (point-extraction) entries: valid_at default, declared class
# ----------------------------------------------------------------------


def _schema_mode_entries(monkeypatch: pytest.MonkeyPatch) -> list[_BulkSetEntry]:
    """Stub schema mode's model call and writes; the entries it hands memory.bulk_set."""
    import server.memory.app.extract.handler as mx
    from server.llm.client import LLMResult
    from server.memory.app.extract import ExtractedRecord

    entries: list[_BulkSetEntry] = []

    async def _fake_bulk(bulk_input):
        entries.extend(bulk_input.entries)

        class _Out:
            written: list = []

        return _Out()

    async def _fake_evidence(input, msgs, **kw):
        return []

    async def _fake_link(*args, **kwargs):
        return 0

    async def _fake_inline(*args, **kwargs):
        return None

    async def _fake_typed(
        msgs, schema, *, max_tokens=1024, observation_date=None, operator_policy=""
    ):
        return (
            ExtractedRecord(record={"name": "x"}),
            LLMResult(text="", tokens_in=0, tokens_out=0, provider="p", model="m"),
        )

    monkeypatch.setattr(mx, "handle_memory_bulk_set", _fake_bulk)
    monkeypatch.setattr(mx, "_write_source_evidence", _fake_evidence)
    monkeypatch.setattr(mx, "_link_written_memories_to_evidence", _fake_link)
    monkeypatch.setattr(mx, "_write_inline_record_projection", _fake_inline)
    monkeypatch.setattr(
        "server.memory.app.extract.extract_typed_record_iterative",
        _fake_typed,
    )
    return entries


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_blacklisted_values")
@pytest.mark.parametrize("declared", ["imported", None])
async def test_schema_mode_entry_carries_the_declared_source_class(
    monkeypatch: pytest.MonkeyPatch, declared: str | None
) -> None:
    """Fails when a record extracted from an imported transcript is not written with the
    class its request declared, as the pipeline's facts are."""
    import server.memory.app.extract.handler as mx
    from server.memory.api.models_bulk import MemorySetFromMessagesInput
    from server.settings import settings

    monkeypatch.setattr(settings, "memory_extract_declared_source_class", True)
    monkeypatch.setattr(
        "server.knowledge.app.conversations.namespace_recording_enabled",
        AsyncMock(return_value=True),
    )
    entries = _schema_mode_entries(monkeypatch)
    await mx.handle_memory_set_from_messages(
        MemorySetFromMessagesInput(
            org="dev",
            namespace="ns",
            agent="a",
            messages=[{"role": "user", "content": "name is x"}],
            memory_key="rec1",
            record_schema={"name": "string"},
            source_class=declared,
        )
    )
    assert [e.source_class for e in entries] == [declared]


@pytest.mark.asyncio
@pytest.mark.usefixtures("no_blacklisted_values")
async def test_schema_mode_entry_defaults_valid_at_from_observation_date(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import server.memory.app.extract.handler as mx
    from server.memory.api.models_bulk import MemorySetFromMessagesInput

    entries = _schema_mode_entries(monkeypatch)
    await mx.handle_memory_set_from_messages(
        MemorySetFromMessagesInput(
            org="dev",
            namespace="ns",
            agent="a",
            messages=[{"role": "user", "content": "name is x"}],
            memory_key="rec1",
            record_schema={"name": "string"},
            observation_date="2023-05-07",
        )
    )

    assert [e.valid_at for e in entries] == [datetime(2023, 5, 7)]
