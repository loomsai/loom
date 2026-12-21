"""The ClickHouse authority sends the record schemas' statements it sent before they had a
Postgres twin, byte for byte, and opens no Postgres pool: every `memory_schema.*` handler,
the schema reads a record write and a kind's first use make, and the instance export's
count of what it leaves behind run against a recorder, and what they sent is compared with
`fixtures/record_schemas_ch_statements.json`.

Regenerate the golden file with `python -m tests.unit.test_record_schemas_ch_path --capture`
only when a ClickHouse statement of these paths changes on purpose."""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import pytest
from fastapi import HTTPException

from server.cli import instance_export
from server.core import pg
from server.memory.api.models_records import (
    MemorySchemaDecisionInput,
    MemorySchemaListInput,
    MemorySchemaRegisterInput,
    SchemaFieldInput,
)
from server.memory.app import kind_records
from server.memory.app import records as h
from server.memory.domain.record_kinds import KINDS
from tests.unit import test_knowledge_sources_ch_path as ch_path
from tests.unit.ch_fake import RecordingCH

GOLDEN = Path(__file__).parent / "fixtures" / "record_schemas_ch_statements.json"
ORG, NS = "acme", "team"
SID = "6f1c9a52-0d7e-4c8b-9a3e-2b1d4c5e6f70"
OTHER = "0b7e4a1c-3d2f-4e5a-8b9c-1d2e3f4a5b6c"
AT = datetime(2026, 1, 2, 3, 4, 5)
FIELDS = [
    SchemaFieldInput(name="title", type="string", required=True, description="what it is"),
    SchemaFieldInput(name="state", type="string", enum_values=["open", "done"], identity=True),
    SchemaFieldInput(name="score", type="number", min_value=0, max_value=10),
]
SCHEMA = {"schema_id": SID, "name": "ticket", "description": "a ticket", "status": "active"}
FIELD_ROWS = [
    {
        "field_name": "title",
        "field_type": "string",
        "required": True,
        "identity": False,
        "enum_values": [],
        "constraints": "{}",
        "description": "what it is",
    }
]


def _register(**changes: Any) -> MemorySchemaRegisterInput:
    body = {"org": ORG, "namespace": NS, "name": "ticket", "description": "a ticket"}
    return MemorySchemaRegisterInput(**(body | {"fields": FIELDS, "created_by": "ana"} | changes))


async def _refused(call: Awaitable[Any]) -> None:
    with pytest.raises(HTTPException) as refused:
        await call
    assert refused.value.status_code == 409


def _schemas(*rows: dict[str, Any]) -> RecordingCH:
    return RecordingCH(strict=False).on("FROM loom.memory_schemas FINAL", list(rows))


# Each call, and the ClickHouse it runs against: one whose reads find the rows given. The
# export reads through the client it is handed, the others through `get_client()`.
CALLS: dict[str, tuple[Callable[[], RecordingCH], Callable[[RecordingCH], Awaitable[Any]]]] = {
    "schema_by_name": (_schemas, lambda _ch: h._schema_by_name(ORG, NS, "ticket")),
    "schema_fields": (_schemas, lambda _ch: h._schema_fields(ORG, NS, SCHEMA)),
    "register": (_schemas, lambda _ch: h.handle_memory_schema_register(_register())),
    "propose_free": (_schemas, lambda _ch: h.handle_memory_schema_propose(_register())),
    "propose_over_active": (
        lambda: _schemas(SCHEMA),
        lambda _ch: _refused(h.handle_memory_schema_propose(_register())),
    ),
    "approve": (
        lambda: _schemas(SCHEMA | {"status": "proposed"}),
        lambda _ch: h.handle_memory_schema_approve(
            MemorySchemaDecisionInput(
                org=ORG, namespace=NS, name="ticket", decision="approve", reviewed_by="bo"
            )
        ),
    ),
    "approve_missing": (
        _schemas,
        lambda _ch: h.handle_memory_schema_approve(
            MemorySchemaDecisionInput(org=ORG, namespace=NS, name="ticket", decision="reject")
        ),
    ),
    "add_fields": (
        _schemas,
        lambda _ch: h.add_schema_fields(
            ORG, NS, SCHEMA, [SchemaFieldInput(name="owner", type="string", description="who")]
        ),
    ),
    "list_active": (
        lambda: _schemas(SCHEMA, SCHEMA | {"schema_id": OTHER, "name": "bug"}).on(
            "FROM loom.memory_schema_fields FINAL", FIELD_ROWS
        ),
        lambda _ch: h.handle_memory_schema_list(MemorySchemaListInput(org=ORG, namespace=NS)),
    ),
    "list_with_proposed": (
        lambda: _schemas(SCHEMA | {"status": "proposed"}),
        lambda _ch: h.handle_memory_schema_list(
            MemorySchemaListInput(org=ORG, namespace=NS, include_proposed=True, limit=5)
        ),
    ),
    "kind_first_use": (
        _schemas,
        lambda _ch: kind_records.ensure_kind_schema("acme-first", NS, KINDS["decision"]),
    ),
    "kind_missing_fields": (
        lambda: _schemas(SCHEMA | {"name": "decision"}).on(
            "FROM loom.memory_schema_fields FINAL", [{"field_name": "title"}]
        ),
        lambda _ch: kind_records.ensure_kind_schema("acme-old", NS, KINDS["decision"]),
    ),
    "export_left_behind": (
        _schemas,
        lambda ch: instance_export._left_behind(ch, [ORG], {ORG: [NS]}),
    ),
}


def _recorded(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[Any]]:
    out: dict[str, list[Any]] = {}
    for label, (make, call) in CALLS.items():
        ch = make().install(monkeypatch, "server.memory.app.records")
        kind_records._COMPLETE.clear()
        asyncio.run(call(ch))
        out[label] = json.loads(json.dumps(ch_path._sent(ch), default=str))
    return out


def _deterministic(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(pg, "enabled", lambda: False)

    def refuse(*_: Any, **__: Any) -> Any:
        raise AssertionError("the ClickHouse authority sent a Postgres statement")

    for name in ("fetch", "fetchrow", "fetchval", "execute", "transaction", "dedicated"):
        monkeypatch.setattr(pg, name, refuse)
    monkeypatch.setattr(h.uuid, "uuid4", lambda: uuid.UUID(SID))
    monkeypatch.setattr(h, "naive_utc_now", lambda: AT)
    monkeypatch.setattr(h, "next_version", lambda: 7)


def test_each_path_sends_the_recorded_statements_and_no_postgres_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _deterministic(monkeypatch)
    golden = json.loads(GOLDEN.read_text(encoding="utf-8"))
    recorded = _recorded(monkeypatch)
    assert recorded.keys() == golden.keys()
    for label, sent in recorded.items():
        assert sent == golden[label], label


def _capture() -> None:
    with pytest.MonkeyPatch.context() as mp:
        _deterministic(mp)
        GOLDEN.write_text(json.dumps(_recorded(mp), indent=1) + "\n", encoding="utf-8")


if __name__ == "__main__":
    if "--capture" in sys.argv:
        _capture()
