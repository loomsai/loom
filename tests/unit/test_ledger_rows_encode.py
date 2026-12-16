"""A ledger row stores a string UTF-8 cannot encode with `?` in its place and a count past
its column's type at the type's maximum, and the insert that carries the row is written."""

from __future__ import annotations

import copy
import dataclasses
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from typing import Any

import pytest

from server.core.ch_writes import encodable_row
from server.identity.store import policy
from server.memory.app import drops, exposure_ledger
from server.memory.store import usage
from server.observability import events
from server.observability import events_stream as es
from server.observability.events import AgentEvent, EventEmitter
from server.settings import settings
from tests.unit.insert_encoding import EncodingClient, encode_insert, encode_otel_insert

TEXT = "x-\ud800"


def _empty_buffers() -> None:
    # The events stream has no reset seam. The suite's conftest empties the usage and
    # drop ledgers and cancels the tasks a test leaves, the drain task among them.
    es._queue.clear()
    es._dropped.clear()


@pytest.fixture(autouse=True)
def _buffers_left_empty(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(settings, "events_stream_flush_interval_s", 60.0)
    monkeypatch.setattr(usage, "_ensure_usage_flusher_started", lambda: None)
    _empty_buffers()
    yield
    _empty_buffers()


def _event(**over: Any) -> AgentEvent:
    fields: dict[str, Any] = {
        "ts": datetime.now(UTC),
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "u",
        "session_id": "s",
        "operation": "memory.search",
        "request_id": "r",
        "latency_ms": 1,
        "success": True,
        "kind": "request",
    }
    return AgentEvent(**{**fields, **over})


def test_encodable_row_puts_a_question_mark_where_utf8_has_no_encoding() -> None:
    row = {
        "cell": TEXT,
        "map": {TEXT: TEXT},
        "array": [TEXT, 1],
        "pair": (TEXT, 1),
        "none": None,
        "valid": "café",
        "number": 3,
    }
    given = copy.deepcopy(row)

    out = encodable_row(row)

    assert out == {
        "cell": "x-?",
        "map": {"x-?": "x-?"},
        "array": ["x-?", 1],
        "pair": ("x-?", 1),
        "none": None,
        "valid": "café",
        "number": 3,
    }
    assert row == given
    assert out["map"] is not row["map"]
    assert out["array"] is not row["array"]


def test_each_insert_stand_in_raises_on_a_string_utf8_cannot_encode() -> None:
    # The tests that expect an insert to be written, here and for the exporters, show it
    # only while the stand-ins raise on the string left as it is.
    row = {**_event().to_row(), "agent": TEXT}

    with pytest.raises(UnicodeEncodeError):
        encode_insert("loom.agent_events", [row])
    with pytest.raises(UnicodeEncodeError):
        encode_otel_insert("default.otel_logs", ["Body"], [[TEXT]])


def test_every_string_column_of_an_op_ledger_row_encodes() -> None:
    # The dataclass's annotations are strings.
    fields = [f.name for f in dataclasses.fields(AgentEvent) if f.type == "str"]
    assert {"agent", "memory_key", "run_id"} <= set(fields)
    cases = {name: _event(**{name: TEXT}) for name in fields}
    cases["args value"] = _event(args={"name": TEXT})
    cases["args key"] = _event(args={TEXT: "v"})

    refused = []
    for name, event in cases.items():
        try:
            encode_insert("loom.agent_events", [_event().to_row(), event.to_row()])
        except UnicodeEncodeError:
            refused.append(name)

    assert refused == []


async def test_an_op_ledger_flush_is_written_when_a_row_holds_a_string_utf8_cannot_encode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = EncodingClient()
    monkeypatch.setattr(events, "get_client", lambda: client)
    emitter = EventEmitter()
    emitter.emit(_event(agent="planner"))
    emitter.emit(_event(agent=TEXT, memory_key=TEXT, args={"name": TEXT}))

    await emitter._flush_once()

    assert [(table, len(rows)) for table, rows in client.inserts] == [("loom.agent_events", 2)]
    assert emitter.dropped_flush_failed == 0
    ordinary, row = client.inserts[0][1]
    assert ordinary["agent"] == "planner"
    assert row["agent"] == "x-?"
    assert row["memory_key"] == "x-?"
    assert row["args"] == {"name": "x-?"}


async def test_an_events_stream_flush_is_written_when_a_row_holds_a_string_utf8_cannot_encode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = EncodingClient()
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    es.record(es.BUDGET_VIOLATION_KIND, {"org": "o", "namespace": "n", "agent": "planner"})
    es.record(es.BUDGET_VIOLATION_KIND, {"org": "o", "namespace": "n", "agent": TEXT})

    assert await es.flush_now() == 2

    assert "flush_failed" not in es.stats()["dropped"]
    assert [(table, len(rows)) for table, rows in client.inserts] == [("loom.events", 2)]
    assert [row["agent"] for row in client.inserts[0][1]] == ["planner", "x-?"]


async def test_a_usage_event_flush_is_written_when_an_event_holds_a_string_utf8_cannot_encode() -> (
    None
):
    client = EncodingClient()
    event: dict[str, Any] = {
        "memory_id": "00000000-0000-0000-0000-000000000001",
        "org": "o",
        "namespace": "n",
        "ch": client,
    }
    await usage.record_usage_event(event_type="recall", agent="planner", **event)
    await usage.record_usage_event(event_type="recall", agent=TEXT, **event)
    label = {**event, "event_type": "used", "actor": "u"}
    await usage.record_usage_event(agent="planner", run_id="r-1", **label)
    await usage.record_usage_event(agent=TEXT, run_id=TEXT, **label)

    await usage._flush_once(client, background=True)

    assert [table for table, _ in client.inserts] == ["loom.memory_usage_events"] * 2
    events_sent, labels_sent = (rows for _, rows in client.inserts)
    assert [(row["agent"], row["run_id"]) for row in events_sent] == [("planner", ""), ("x-?", "")]
    assert [(row["agent"], row["run_id"]) for row in labels_sent] == [
        ("planner", "r-1"),
        ("x-?", "x-?"),
    ]
    assert usage._USAGE_BUFFER == []
    assert usage._LABEL_RETRY == []


async def test_a_drop_ledger_flush_is_written_when_a_row_holds_a_string_utf8_cannot_encode(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = EncodingClient()
    monkeypatch.setattr("server.core.ch.get_client", lambda: client)
    drops.record_drop("o", "n", "write", "why", item="k")
    drops.record_drop("o", "n", "write", "why", item=TEXT)

    assert await drops.flush_drops() == 2

    assert drops.pending_count() == 0
    assert [(table, len(rows)) for table, rows in client.inserts] == [("loom.memory_drops", 2)]
    assert [row["item"] for row in client.inserts[0][1]] == ["k", "x-?"]


def _exposure(**over: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "operation": "memory.search",
        "org": "o",
        "namespace": "n",
        "keys": ["k"],
    }
    return exposure_ledger.build_row(**{**fields, **over})


def _decision(**over: Any) -> dict[str, Any]:
    fields: dict[str, Any] = {
        "org": "o",
        "namespace": "n",
        "agent": "a",
        "user_id": "u",
        "session_id": "s",
        "operation": "memory.search",
        "request_id": "r",
        "mode": "enforce",
        "decision": "deny",
        "enforced": True,
        "determining_rules": ["rule-1"],
        "errors": [],
        "detail": {},
        "latency_ms": 1,
    }
    return policy.decision_row(**{**fields, **over})


_TABLE = {_exposure: "loom.memory_exposures", _decision: "loom.policy_decisions"}


@pytest.mark.parametrize(
    ("build", "over", "column", "stored"),
    [
        pytest.param(_exposure, {"agent": TEXT}, "agent", "x-?", id="exposure-agent"),
        pytest.param(_exposure, {"user_id": TEXT}, "user_id", "x-?", id="exposure-user"),
        pytest.param(_exposure, {"session_id": TEXT}, "session_id", "x-?", id="exposure-session"),
        pytest.param(_exposure, {"run_id": TEXT}, "run_id", "x-?", id="exposure-run"),
        pytest.param(_exposure, {"keys": [TEXT]}, "returned_keys", ["x-?"], id="exposure-keys"),
        pytest.param(_exposure, {"top_k": 100_000}, "top_k", 65_535, id="exposure-top-k"),
        pytest.param(
            _exposure,
            {"keys": [f"k{n}" for n in range(70_000)]},
            "returned_count",
            65_535,
            id="exposure-returned-count",
        ),
        pytest.param(
            _exposure, {"below_floor": 70_000}, "below_floor_count", 65_535, id="exposure-below"
        ),
        pytest.param(_decision, {"agent": TEXT}, "agent", "x-?", id="decision-agent"),
        pytest.param(_decision, {"user_id": TEXT}, "user_id", "x-?", id="decision-user"),
        pytest.param(_decision, {"session_id": TEXT}, "session_id", "x-?", id="decision-session"),
        pytest.param(_decision, {"errors": [TEXT]}, "errors", ["x-?"], id="decision-errors"),
    ],
)
def test_an_exposure_row_and_a_policy_decision_row_encode(
    build: Callable[..., dict[str, Any]], over: dict[str, Any], column: str, stored: Any
) -> None:
    row = build(**over)

    encode_insert(_TABLE[build], [build(), row])

    assert row[column] == stored
