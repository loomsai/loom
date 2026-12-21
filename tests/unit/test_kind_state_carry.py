"""A kind row's status and set-aside tags are the server's: every write keeps the head's and
drops the caller's, in any case, and a move carries the source's to its new key.

Each case builds the row a writer would store over a hypothesis whose head holds
`kind-status:supported`, `kind-status-by:exp:A` and `set-aside:scope`, from a caller that
sends `Kind-Status:refuted` and `set-aside:priority` beside a plain tag, with the write
path's existing fakes."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.core.errors import OverloadedError, handler_failure_detail
from server.core.hashing import sha256_value
from server.memory.api.models_crud import (
    MemoryAmendInput,
    MemorySetInput,
    MemoryUpdateByIdInput,
)
from server.memory.api.models_import import MemoryImportInput
from server.memory.app import amend, kind_records
from server.memory.app import move as mv
from server.memory.app import update as update_mod
from server.memory.app import write as write_mod
from server.memory.app.memory_import import _bulk_input
from server.memory.app.set_commit import _SetWrite
from server.memory.app.write import _set_build_memory_row
from server.memory.domain import record_kinds as rk
from server.memory.domain.decision_schema import PEOPLE_FAMILY
from server.memory.store import MemoryRow
from tests.unit.test_bulk_rows_carry_labels import _build, _stored
from tests.unit.test_memory_move import _TO, _Harness, _inp, _move, _source
from tests.unit.test_memory_update_by_key import _ID_A, _cand, _row
from tests.unit.test_memory_update_by_key import wired as wired  # the update path's fakes

STATE = ["kind-status:supported", "kind-status-by:exp:A", "set-aside:scope"]
SENT = ["Kind-Status:refuted", "set-aside:priority", "latency"]


def _reserved(tags: list[str]) -> list[str]:
    return [t for t in tags if rk.is_reserved(t)]


def _set_row(existing: MemoryRow | None) -> dict[str, Any]:
    w = _SetWrite(
        input=MemorySetInput(
            org="o",
            namespace="n",
            agent="a",
            memory_key="k",
            memory_type="hypothesis",
            value="The cache is cold after a deploy",
            tags=SENT,
        ),
        version=1,
        retyped_from="",
        existing=existing,
        expires_at=None,
        serialized_value='"The cache is cold after a deploy"',
    )
    _set_build_memory_row(w)
    return w.memory_row


def test_memory_set_carries_the_heads_state() -> None:
    head = _stored("The cache is cold", memory_type="hypothesis", tags=["old", *STATE])
    assert _set_row(head)["tags"] == ["latency", *STATE]


def test_a_first_write_keeps_no_reserved_tag() -> None:
    assert _set_row(None)["tags"] == ["latency"]


def _written(ch: Any) -> dict[str, Any]:
    (row,) = [r for table, rows in ch.inserts if table == "loom.memory" for r in rows]
    return row


async def test_update_by_id_carries_the_heads_state(wired: Any) -> None:
    ch = wired([_cand(_ID_A)], _row(memory_type="hypothesis", tags=["old", *STATE]))
    out = await update_mod.handle_memory_update_by_id(
        MemoryUpdateByIdInput(org="test", memory_id=_ID_A, tags=SENT)
    )
    assert out.updated
    tags = _written(ch)["tags"]
    # A revision lowercases the caller's tags; the head's keep their case.
    assert "old" not in tags and "latency" in tags
    assert _reserved(tags) == STATE


async def test_update_by_id_without_tags_keeps_them(wired: Any) -> None:
    ch = wired([_cand(_ID_A)], _row(memory_type="hypothesis", tags=["old", *STATE]))
    out = await update_mod.handle_memory_update_by_id(
        MemoryUpdateByIdInput(org="test", memory_id=_ID_A, value="The cache warms in a minute")
    )
    assert out.updated
    tags = _written(ch)["tags"]
    assert "old" in tags and _reserved(tags) == STATE


async def test_amend_keeps_the_heads_state() -> None:
    start = datetime.now(UTC) - timedelta(days=30)
    end = start + timedelta(days=10)
    head = _stored(
        "The cache is cold",
        memory_type="hypothesis",
        tags=["old", *STATE],
        created_at=(start - timedelta(days=30)).replace(tzinfo=None),
    )
    text = "The cache was cold that week"
    sent = MemoryAmendInput(
        org="o", namespace="n", memory_key="k", value=text, valid_from=start, valid_to=end
    )
    correction = await amend._correction_row(
        sent, head, json.dumps(text), sha256_value(text), version=5, start=start, end=end
    )
    copy, _moved = amend._head_copy(head, version=7, end=end)
    for row in (correction, copy):
        assert _reserved(row["tags"]) == STATE


async def test_bulk_set_carries_each_heads_state(monkeypatch: pytest.MonkeyPatch) -> None:
    head = _stored("The cache is cold", memory_type="hypothesis", tags=["old", *STATE])
    state = await _build(
        monkeypatch,
        head,
        {"memory_key": "k", "memory_type": "hypothesis", "value": "Cold", "tags": SENT},
        {"memory_key": "fresh", "value": "A new fact", "tags": SENT},
    )
    by_key = {row["memory_key"]: row for row in state.memory_rows}
    assert "latency" in by_key["k"]["tags"] and _reserved(by_key["k"]["tags"]) == STATE
    assert _reserved(by_key["fresh"]["tags"]) == []
    # The embedding row copies the memory row's tags, the carried ones included.
    (emb,) = [e for e in state.embedding_rows if e["memory_key"] == "k"]
    assert emb["tags"] == by_key["k"]["tags"]


async def test_import_carries_the_heads_state(monkeypatch: pytest.MonkeyPatch) -> None:
    sent = MemoryImportInput(
        org="o", namespace="n", agent="a", entries=[{"value": "Cold", "tags": SENT}]
    )
    (entry,) = _bulk_input(sent, [(sent.entries[0], "k")]).entries
    head = _stored("The cache is cold", memory_type="hypothesis", tags=["old", *STATE])
    state = await _build(monkeypatch, head, entry.model_dump(exclude_none=True))
    (row,) = state.memory_rows
    assert "latency" in row["tags"] and _reserved(row["tags"]) == STATE


def _hypothesis(**over: Any) -> MemoryRow:
    return _source(memory_type="hypothesis", value="The cache is cold", **over)


class _Stored:
    """memory.set as the harness records it, plus the tags of the row memory.set builds
    over `head`, the writer's live row at the destination key (None: the key is free),
    inside whatever the move runs it in."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, h: _Harness, head: MemoryRow | None = None
    ) -> None:
        self.tags: list[list[str]] = []
        record = write_mod.handle_memory_set

        async def _set(inp: Any) -> Any:
            w = _SetWrite(
                input=inp,
                version=1,
                retyped_from="",
                existing=head,
                expires_at=None,
                serialized_value=json.dumps(inp.value),
            )
            _set_build_memory_row(w)
            self.tags.append(w.memory_row["tags"])
            return await record(inp)

        monkeypatch.setattr(write_mod, "handle_memory_set", _set)


def _gate(monkeypatch: pytest.MonkeyPatch, *, open: bool) -> list[int]:
    asked: list[int] = []

    async def _open() -> bool:
        asked.append(1)
        return open

    monkeypatch.setattr(kind_records, "kinds_open", _open)
    return asked


def test_move_carries_the_sources_state(monkeypatch: pytest.MonkeyPatch) -> None:
    _gate(monkeypatch, open=True)
    h = _Harness(monkeypatch, source=_hypothesis(tags=["cache", *STATE]))
    stored = _Stored(monkeypatch, h)
    _move(_inp())
    (s,) = h.set_inputs
    assert s.memory_key == _TO and s.tags == ["cache", *STATE]
    # The destination write runs inside state_writer(RESERVED): the state lands.
    assert stored.tags == [["cache", *STATE]]


def test_move_never_takes_reserved_tags_from_the_caller(monkeypatch: pytest.MonkeyPatch) -> None:
    _gate(monkeypatch, open=True)
    h = _Harness(monkeypatch, source=_hypothesis(tags=["cache", *STATE]))
    stored = _Stored(monkeypatch, h)
    _move(_inp(tags=SENT))
    (s,) = h.set_inputs
    assert s.tags == ["latency", *STATE]
    assert stored.tags == [["latency", *STATE]]

    # A row of no kind carries nothing, and a caller's reserved tag still never lands.
    plain = _Harness(monkeypatch, source=_source(tags=["alert", *STATE]))
    stored = _Stored(monkeypatch, plain)
    asked = _gate(monkeypatch, open=False)
    _move(_inp(tags=SENT))
    assert plain.set_inputs[0].tags == ["latency"] and stored.tags == [["latency"]]
    assert asked == []


def test_move_onto_a_key_with_state_keeps_only_the_sources(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The writer already holds a refuted, set-aside hypothesis at the destination key.
    held = ["kind-status:refuted", "kind-status-by:exp:B", "set-aside:premise", "held"]
    there = _hypothesis(memory_key=_TO, tags=held)
    asked = _gate(monkeypatch, open=False)
    h = _Harness(monkeypatch, source=_hypothesis(tags=["cache"]))
    stored = _Stored(monkeypatch, h, head=there)
    _move(_inp())
    # A source with no state writes none, and the destination's goes with its claim.
    assert stored.tags == [["cache"]] and asked == []

    _gate(monkeypatch, open=True)
    h = _Harness(monkeypatch, source=_hypothesis(tags=["cache", *STATE]))
    stored = _Stored(monkeypatch, h, head=there)
    _move(_inp())
    assert stored.tags == [["cache", *STATE]]


def test_move_of_a_kind_row_with_state_refuses_while_the_gate_is_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asked = _gate(monkeypatch, open=False)
    h = _Harness(monkeypatch, source=_hypothesis(tags=["cache", *STATE]))
    with pytest.raises(OverloadedError) as raised:
        asyncio.run(mv.handle_memory_move(_inp()))
    assert raised.value.extra["retry_after_s"] == 30 and asked == [1]
    # memory.move is not idempotent, but the refusal came before any write: resendable.
    detail = handler_failure_detail(raised.value.to_detail(), 503, idempotent=False)
    assert detail["retryable"] is True
    assert h.set_inputs == [] and h.ch.inserts == [] and h.delete_inputs == []

    # A kind row with no state moves while the gate is closed.
    h = _Harness(monkeypatch, source=_hypothesis(tags=["cache"]))
    _move(_inp())
    assert h.set_inputs[0].tags == ["cache"] and asked == [1]


# A decision's people tags are reserved too: only the writer of the decision's record
# replaces them, inside `state_writer(PEOPLE_FAMILY)`.
PEOPLE = ["decision:owner:k1", "decision:maker:k2"]


def test_the_people_prefixes_are_reserved_in_any_case() -> None:
    assert set(rk.RESERVED) >= set(PEOPLE_FAMILY)
    for tag in ("decision:owner:k1", "Decision:Maker:K2", "DECISION:OWNER:"):
        assert rk.is_reserved(tag)
    assert not rk.is_reserved("decision:outcome-known")
    # No reserved prefix starts another, so each tag has one family.
    assert not any(a != b and a.startswith(b) for a in rk.RESERVED for b in rk.RESERVED)


def test_a_callers_people_tags_are_dropped_and_the_heads_kept() -> None:
    sent = ["Decision:Owner:k9", "decision:maker:k9", "latency"]
    head = ["old", *STATE, *PEOPLE]
    assert rk.carry_state(sent, head) == ["latency", *STATE, *PEOPLE]


def test_the_people_writer_replaces_the_heads_people_tags_only() -> None:
    sent = ["latency", "decision:owner:k3", "Kind-Status:refuted"]
    with rk.state_writer(PEOPLE_FAMILY):
        tags = rk.carry_state(sent, ["old", *STATE, *PEOPLE])
    # The kind status and set-aside tags stay the head's; the people tags are the call's.
    assert tags == ["latency", "decision:owner:k3", *STATE]


def test_a_clients_lowercase_people_tag_stays_and_a_mixed_case_one_goes() -> None:
    # Tags a client stored on a build that did not reserve the prefixes.
    head = ["decision:owner:x", "Decision:Owner:y", "plain"]
    assert rk.carry_state(["other"], head) == ["other", "decision:owner:x"]
    assert rk.holds_reserved(["decision:owner:x"]) and not rk.holds_reserved(["Decision:Owner:y"])


def test_memory_set_keeps_the_heads_people_tags() -> None:
    head = _stored("The cache is cold", memory_type="hypothesis", tags=["old", *STATE, *PEOPLE])
    assert _set_row(head)["tags"] == ["latency", *STATE, *PEOPLE]
