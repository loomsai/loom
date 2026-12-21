"""A record write's ids and times are refused at the wire when the record's columns cannot
hold them: a field's evidence_id and the record's memory_id are a UUID or nothing, and
valid_at and valid_to fall between 1970 and 2106, as does the valid_at of decision.record,
which writes a record too. Not a serialization 500 at the ClickHouse insert, nor, under
Postgres, a committed record whose job ClickHouse refuses."""

from datetime import UTC, datetime
from typing import Any

import pytest
from pydantic import ValidationError

from server.memory.api.models_decision import DecisionRecordInput
from server.memory.api.models_records import MemoryRecordWriteInput, RecordFieldInput

U = "64368ddd-7f23-46a7-befb-36fea4438627"


def test_uuid_and_empty_are_accepted() -> None:
    assert RecordFieldInput(value="x", evidence_id=None).evidence_id is None
    assert RecordFieldInput(value="x", evidence_id="").evidence_id is None
    assert RecordFieldInput(value="x", evidence_id="  ").evidence_id is None
    assert RecordFieldInput(value="x", evidence_id=U).evidence_id == U
    assert RecordFieldInput(value="x", evidence_id=U.upper()).evidence_id == U


def test_free_text_is_refused_with_a_reason() -> None:
    with pytest.raises(ValidationError, match="memory.evidence"):
        RecordFieldInput(value="x", evidence_id="ev-123")


def _write(**over: Any) -> MemoryRecordWriteInput:
    body = {"org": "o", "namespace": "n", "schema_name": "s", "fields": {"a": {"value": "x"}}}
    return MemoryRecordWriteInput.model_validate(body | over)


def test_a_memory_id_is_a_uuid_or_nothing() -> None:
    assert _write().memory_id is None
    assert _write(memory_id="").memory_id is None
    assert _write(memory_id=" ").memory_id is None
    assert _write(memory_id=U.upper()).memory_id == U


@pytest.mark.parametrize("memory_id", ["123", "mem-1", f"{U}0"])
def test_a_memory_id_that_is_no_uuid_is_refused(memory_id: str) -> None:
    # '123' was stored padded as a UUID by ClickHouse's client, and failed a Postgres head.
    with pytest.raises(ValidationError, match="memory_id must be a memory id"):
        _write(memory_id=memory_id)


@pytest.mark.parametrize(
    ("field", "at"),
    [
        ("valid_at", datetime(1900, 1, 1)),
        ("valid_at", datetime(1969, 12, 31, 23, 59, 59, tzinfo=UTC)),
        ("valid_to", datetime(2106, 2, 7, 6, 28, 16)),
        ("valid_to", datetime(9999, 12, 31)),
    ],
)
def test_a_time_the_record_columns_cannot_hold_is_refused(field: str, at: datetime) -> None:
    with pytest.raises(ValidationError, match="between 1970 and 2106"):
        _write(**{field: at})


def test_the_edges_of_the_range_are_accepted() -> None:
    first, last = datetime(1970, 1, 1, tzinfo=UTC), datetime(2106, 2, 7, 6, 28, 15)
    written = _write(valid_at=first, valid_to=last)
    assert (written.valid_at, written.valid_to) == (first, last)


def _decision(**over: Any) -> DecisionRecordInput:
    body = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "category": "c",
        "scenario": "s",
        "reasoning": "r",
        "outcome": "x",
    }
    return DecisionRecordInput.model_validate(body | over)


@pytest.mark.parametrize("at", [datetime(1900, 1, 1), datetime(2106, 2, 7, 6, 28, 16)])
def test_a_decision_time_its_record_cannot_hold_is_refused(at: datetime) -> None:
    """decision.record writes its memory row before its record, so the time is refused
    before either."""
    with pytest.raises(ValidationError, match="between 1970 and 2106"):
        _decision(valid_at=at)


def test_a_decision_time_at_the_first_edge_or_omitted_is_accepted() -> None:
    first = datetime(1970, 1, 1, tzinfo=UTC)
    assert _decision(valid_at=first).valid_at == first
    assert _decision().valid_at is None
