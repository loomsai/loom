"""Op ledger rows for the cost tests. `event_row` is a `loom.agent_events` row as this
build's ledger writes it, the turn columns and `cost_by_model` included; `n1_event_row`
is the same row as a build that writes neither stores it, so its columns read their
defaults. `insert_sql` stores rows in a test's ClickHouse under the table's own column
types."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from server.observability.events import AgentEvent
from tests.unit.schema_ddl import columns

# The columns a build that predates the turn identity and the per-model costs never names.
N1_ABSENT = ("prompt_id", "tool_call_id", "bot", "audience", "unpriced_calls", "cost_by_model")
# A column's type ends where its first modifier starts.
_MODIFIER = re.compile(r" (?:DEFAULT|MATERIALIZED|ALIAS|CODEC)\b")


def event_row(**fields: Any) -> dict[str, Any]:
    """An `AgentEvent` row: a request in acme's team-a by default, with `fields` over it."""
    event = {
        "ts": datetime.now(UTC),
        "org": "acme",
        "namespace": "team-a",
        "agent": "agent-a",
        "user_id": "-",
        "session_id": "-",
        "operation": "memory.ask",
        # The table drops a repeat of an identical insert.
        "request_id": uuid.uuid4().hex,
        "latency_ms": 10,
        "success": True,
        "kind": "request",
        **fields,
    }
    return AgentEvent(**event).to_row()


def n1_event_row(**fields: Any) -> dict[str, Any]:
    """`event_row` without the columns of the turn identity and the per-model costs."""
    return {k: v for k, v in event_row(**fields).items() if k not in N1_ABSENT}


def _json(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    if isinstance(value, Decimal):
        # At most six places: the shortest float text is the same digits.
        return float(value)
    if isinstance(value, (list, tuple)):
        return [_json(v) for v in value]
    return value


def insert_sql(table: str, rows: Sequence[dict[str, Any]]) -> str:
    """The INSERT that stores `rows` (one key set) in `table` ('loom.<name>'), each value
    read as its column's type in schemas/schema.sql."""
    declared = columns(table.removeprefix("loom."))
    names = list(rows[0])
    structure = ", ".join(f"{n} {_MODIFIER.split(declared[n], maxsplit=1)[0]}" for n in names)
    data = "\n".join(json.dumps({n: _json(r[n]) for n in names}) for r in rows)
    listed = ", ".join(names)
    # A tuple is written as a JSON array, in its elements' order.
    return (
        f"INSERT INTO {table} ({listed}) "
        f"SELECT {listed} FROM format(JSONEachRow, '{structure}', $${data}$$) "
        "SETTINGS input_format_json_named_tuples_as_objects = 0"
    )
