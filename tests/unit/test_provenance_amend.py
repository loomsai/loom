"""The `amend:` marker of a bounded correction: who may write it, which version keeps
it, how its trace is classed, and the two stamps memory.amend draws."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any

import pytest

from server.core.hashing import sha256_value
from server.memory.api.models_crud import MemoryAmendInput
from server.memory.app import amend
from server.memory.domain import delete_marks, provenance
from server.memory.domain.past_time import is_correction
from server.memory.store import MemoryRow, rows


def test_class_is_read_through_the_prefix() -> None:
    """A correction written with a tool's trace keeps that trace's class."""
    for prefix, cls in provenance._TRACE_PREFIXES:
        trace = prefix + "x"
        assert provenance.class_from_trace(delete_marks.amend_trace(trace)) == cls
        assert provenance.class_from_trace(trace) == cls
    assert provenance.class_from_trace(delete_marks.amend_trace("")) == ""
    assert provenance.class_from_trace(delete_marks.amend_trace("a note")) == ""


def test_caller_may_not_store_the_marker() -> None:
    """A plain write that stored the prefix would read as a bounded correction."""
    with pytest.raises(ValueError, match="amend:"):
        delete_marks.caller_trace("amend:x")
    assert delete_marks.caller_trace("amended by hand") == "amended by hand"


def test_a_carried_trace_drops_the_marker() -> None:
    """A later version that carries a correction's trace is an ordinary row."""
    assert delete_marks.carried_trace("amend:x") == "x"
    assert delete_marks.carried_trace("amend:") == ""
    assert not is_correction(delete_marks.carried_trace("amend:conversation:t1"))
    assert delete_marks.copied_trace("amend:copy_rule:r@1") == ""
    assert delete_marks.carried_trace("conversation:t1") == "conversation:t1"


def test_the_marker_is_the_one_the_past_time_rule_reads() -> None:
    assert delete_marks.is_amend(delete_marks.amend_trace("x"))
    assert is_correction(delete_marks.amend_trace(""))
    assert not delete_marks.is_amend("x")
    assert not delete_marks.is_amend(None)


@pytest.mark.parametrize("last", [997, 998, 999])
def test_amend_versions_share_a_microsecond(monkeypatch: pytest.MonkeyPatch, last: int) -> None:
    """Two stamps in different microseconds leave a record time that holds the
    correction without the head's copy above it."""
    drawn = 1_796_799_168_003_525_000 + last
    monkeypatch.setattr(rows, "next_version", lambda: drawn)
    correction, head = rows.amend_versions(SimpleNamespace(version=drawn - 5_000))
    assert head == correction + 2
    assert correction // 1000 == head // 1000
    assert correction >= drawn


def test_amend_versions_outrank_a_head_stamped_ahead(monkeypatch: pytest.MonkeyPatch) -> None:
    """Over a head whose writer's clock runs ahead, both stamps still sit above it."""
    monkeypatch.setattr(rows, "next_version", lambda: 1_000_000)
    ahead = 5_000_000_998
    correction, head = rows.amend_versions(SimpleNamespace(version=ahead))
    assert ahead < correction < head == correction + 2
    assert correction // 1000 == head // 1000


_START = datetime.now(UTC) - timedelta(days=30)


async def _correction(head_text: str, text: str, **cols: Any) -> dict[str, Any]:
    """The correction row memory.amend builds for `text` over a head holding `head_text`."""
    head = MemoryRow(
        memory_id="11111111-1111-1111-1111-111111111111",
        org="o",
        namespace="n",
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="k",
        memory_type="semantic",
        value=head_text,
        content_sha256=sha256_value(head_text),
        version=1,
        confidence=1.0,
        pinned=False,
        expires_at=None,
        created_at=(_START - timedelta(days=30)).replace(tzinfo=None),
        actor="human:first",
        **cols,
    )
    end = _START + timedelta(days=10)
    sent = MemoryAmendInput(
        org="o", namespace="n", memory_key="k", value=text, valid_from=_START, valid_to=end
    )
    return await amend._correction_row(
        sent, head, json.dumps(text), sha256_value(text), version=5, start=_START, end=end
    )


async def test_a_correction_keeps_only_the_entities_its_text_names() -> None:
    """As a revision does: an entity only the head's text names would describe the
    corrected text on a read inside the span."""
    row = await _correction(
        "Alice owns the Berlin rota", "Bob covered for Alice", entities=["Alice", "Berlin"]
    )
    assert row["entities"] == ["Alice"]


async def test_a_correction_with_the_heads_text_keeps_its_entities() -> None:
    text = "Alice owns the Berlin rota"
    row = await _correction(text, text, entities=["Alice", "Berlin"])
    assert row["entities"] == ["Alice", "Berlin"]


@pytest.mark.parametrize(("text", "expected_origin"), [("corrected", ""), ("original", "codex")])
async def test_a_correction_keeps_capture_origin_only_for_unchanged_content(
    text: str, expected_origin: str
) -> None:
    row = await _correction(
        "original", text, capture_origin="codex", capture_sha256=sha256_value("original")
    )
    assert row["capture_origin"] == expected_origin


def test_a_copy_of_a_head_that_ended_with_no_known_start_takes_the_spans_end() -> None:
    """A head that ended with no start known reads as held from the earliest time, so
    every span ends after its start: the copy above the correction states the span's end
    as its start, and the head answers before the span. Fails when the copy keeps the
    unknown start, which a build reading only the copy's own columns would serve inside
    the span."""
    fact_end = (_START + timedelta(days=20)).replace(tzinfo=None)
    head = MemoryRow(
        memory_id="11111111-1111-1111-1111-111111111111",
        org="o",
        namespace="n",
        agent="a",
        user_id="-",
        session_id="-",
        memory_key="k",
        memory_type="semantic",
        value="A",
        content_sha256=sha256_value("A"),
        version=1,
        confidence=1.0,
        pinned=False,
        expires_at=None,
        created_at=(_START + timedelta(days=25)).replace(tzinfo=None),
        temporal_anchor=fact_end,
        valid_to=fact_end,
    )
    span_end = _START + timedelta(days=10)
    row, moved = amend._head_copy(head, version=7, end=span_end)
    assert moved
    assert row["valid_at"] == span_end


def test_move_marker_reserved() -> None:
    """A caller that stored the move marker could hand its row another row's history."""
    marker = delete_marks.MOVE_MARK + '{"id": "m1", "key": "old/key"}'
    for trace in (f"a note{marker}", marker.lstrip("\n")):
        with pytest.raises(ValueError, match="moved:"):
            delete_marks.caller_trace(trace)
    assert delete_marks.caller_trace("moved to the new key by hand") == (
        "moved to the new key by hand"
    )
    assert delete_marks.moved_from(f"a note{marker}") == ("m1", "old/key")
    assert delete_marks.moved_from("a note") is None
    assert delete_marks.moved_from(delete_marks.MOVE_MARK + "not json") is None
