"""The built-in `decision` schema grows with the record: `ensure_kind_schema` adds to a
namespace's active schema the optional fields a build that predates them did not
register, never a second schema of the name, and every record write, the outcome's
included, runs it first and validates with sequential reads."""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from server.core.ch import sequential_reads_active
from server.memory.api.models_decision import DecisionOutcomeInput
from server.memory.api.models_records import SchemaFieldInput
from server.memory.app import decision as h
from server.memory.app import records as hrec
from server.memory.app.kind_records import ensure_kind_schema
from server.memory.domain.decision_schema import SCHEMA_FIELDS
from server.memory.domain.record_kinds import KINDS
from server.memory.domain.record_kinds import SCHEMA_FIELDS as KIND_FIELDS
from tests.unit.ch_fake import RecordingCH
from tests.unit.decision_inputs import record_input
from tests.unit.test_decision_ops import env as env  # the fixture

SID = "6f1c9a52-0d7e-4c8b-9a3e-2b1d4c5e6f70"
NAMES = [f["name"] for f in SCHEMA_FIELDS]
# The fields a build before decision provenance registered.
OLD = NAMES[:10]
PROVENANCE = ["answered_via", "addressed_to", "question_id"]
# The people fields and the version keys, after the provenance fields.
LINEAGE = [
    "decision_maker_basis",
    "decision_maker_ref",
    "owner",
    "owner_basis",
    "owner_ref",
    "due",
    "due_basis",
    "due_text",
    "scope",
    "origin_item",
    "source_gone",
    "rederived_from",
    "scrubbed",
    "revision",
]
NEW = [*PROVENANCE, *LINEAGE]


def _store(monkeypatch: pytest.MonkeyPatch, stored: list[str] | None) -> RecordingCH:
    """A namespace whose active `decision` schema holds `stored`; None for a namespace
    with no such schema."""
    schemas = [] if stored is None else [{"schema_id": SID, "name": "decision", "status": "active"}]
    ch = (
        RecordingCH()
        .on("FROM loom.memory_schemas FINAL", schemas)
        .on("FROM loom.memory_schema_fields FINAL", [{"field_name": n} for n in stored or []])
    )
    return ch.install(monkeypatch, "server.memory.app.records")


def test_the_later_fields_are_appended_optional() -> None:
    """A writer of a build that predates them omits them, so none may be required, and an
    identity field would change every key. Each is a scalar: a person's ref is a JSON
    string."""
    assert NAMES[10:] == NEW
    assert all(not f.get("required") and not f.get("identity") for f in SCHEMA_FIELDS[10:])
    types = {f["name"]: f["type"] for f in SCHEMA_FIELDS[10:]}
    assert {n for n, t in types.items() if t != "string"} == {"source_gone", "scrubbed", "revision"}
    assert (types["source_gone"], types["scrubbed"], types["revision"]) == (
        "boolean",
        "boolean",
        "integer",
    )


@pytest.mark.asyncio
async def test_an_old_active_schema_gains_the_missing_fields_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ch = _store(monkeypatch, OLD)
    await ensure_kind_schema("o", "n", KINDS["decision"])
    added = ch.inserted("loom.memory_schema_fields")
    assert [r["field_name"] for r in added] == NEW
    assert {r["schema_id"] for r in added} == {SID}
    assert all((r["org"], r["namespace"]) == ("o", "n") for r in added)
    assert not any(r["required"] or r["identity"] for r in added)
    assert len({r["version"] for r in added}) == 1
    assert ch.inserted("loom.memory_schemas") == [], "never a second schema of the name"
    # The schema is remembered complete: the next write reads no field list.
    reads = len(ch.statements("FROM loom.memory_schema_fields"))
    await ensure_kind_schema("o", "n", KINDS["decision"])
    assert len(ch.statements("FROM loom.memory_schema_fields")) == reads
    assert len(ch.inserted("loom.memory_schema_fields")) == len(NEW)


@pytest.mark.asyncio
async def test_a_complete_schema_gains_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _store(monkeypatch, NAMES)
    await ensure_kind_schema("o", "n", KINDS["decision"])
    assert ch.inserted("loom.memory_schema_fields") == []


@pytest.mark.asyncio
async def test_a_hand_registered_schema_gains_only_optional_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A schema registered under the name without a required field keeps failing the
    record write as it did; the evolution adds only what an older build may leave out."""
    ch = _store(monkeypatch, [n for n in OLD if n not in ("category", "confidence")])
    await ensure_kind_schema("o", "n", KINDS["decision"])
    added = [r["field_name"] for r in ch.inserted("loom.memory_schema_fields")]
    assert added == ["confidence", *NEW]


@pytest.mark.asyncio
async def test_a_fresh_namespace_registers_every_field(monkeypatch: pytest.MonkeyPatch) -> None:
    ch = _store(monkeypatch, None)
    await ensure_kind_schema("o", "n", KINDS["decision"])
    (schema,) = ch.inserted("loom.memory_schemas")
    assert schema["name"] == "decision" and schema["status"] == "active"
    rows = ch.inserted("loom.memory_schema_fields")
    assert sorted(r["field_name"] for r in rows) == sorted(NAMES) and len(rows) == len(NAMES)
    assert {r["schema_id"] for r in rows} == {schema["schema_id"]}


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["requirement", "hypothesis", "experiment"])
async def test_each_kind_registers_its_own_schema(
    monkeypatch: pytest.MonkeyPatch, kind: str
) -> None:
    ch = (
        RecordingCH()
        .on("FROM loom.memory_schemas FINAL", [])
        .on("FROM loom.memory_schema_fields FINAL", [])
        .install(monkeypatch, "server.memory.app.records")
    )
    await ensure_kind_schema("o", "n", KINDS[kind])
    (schema,) = ch.inserted("loom.memory_schemas")
    assert (schema["name"], schema["created_by"]) == (kind, f"loom:{kind}")
    rows = ch.inserted("loom.memory_schema_fields")
    assert sorted(r["field_name"] for r in rows) == sorted(f["name"] for f in KIND_FIELDS[kind])


@pytest.mark.asyncio
@pytest.mark.parametrize("flag", ["required", "identity"])
async def test_a_schema_in_use_gains_optional_fields_only(
    monkeypatch: pytest.MonkeyPatch, flag: str
) -> None:
    ch = _store(monkeypatch, OLD)
    field = SchemaFieldInput(name="urgency", type="string", **{flag: True})
    with pytest.raises(ValueError, match="optional fields only"):
        await hrec.add_schema_fields("o", "n", {"schema_id": SID, "name": "decision"}, [field])
    assert ch.inserted("loom.memory_schema_fields") == []


def test_an_outcome_in_an_old_namespace_evolves_before_its_record_write(
    env: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The outcome rewrites the record with every field: its schema gains the provenance
    fields first, and both the evolution's reads and the record write's read
    sequentially."""
    _, calls, _ = env
    recorded = asyncio.run(h.handle_decision_record(record_input()))
    events: list[tuple[str, Any]] = []

    async def old_schema(org: str, ns: str, name: str) -> dict[str, Any]:
        events.append(("schema", sequential_reads_active()))
        return {"status": "active", "schema_id": SID}

    async def old_fields(org: str, ns: str, schema: dict[str, Any]) -> list[dict[str, Any]]:
        events.append(("fields", sequential_reads_active()))
        return [{"field_name": n} for n in OLD]

    async def evolve(
        org: str, ns: str, schema: dict[str, Any], fields: list[SchemaFieldInput]
    ) -> int:
        events.append(("evolve", [f.name for f in fields]))
        return len(fields)

    write = hrec.write_record

    async def record_write(inp: Any, **kw: Any) -> Any:
        events.append(("record", sequential_reads_active()))
        return await write(inp, **kw)

    monkeypatch.setattr(hrec, "_schema_by_name", old_schema)
    monkeypatch.setattr(hrec, "_schema_fields", old_fields)
    monkeypatch.setattr(hrec, "add_schema_fields", evolve)
    monkeypatch.setattr(hrec, "write_record", record_write)
    asyncio.run(
        h.handle_decision_outcome(
            DecisionOutcomeInput(
                org="o", namespace="n", memory_key=recorded.memory_key, realized_outcome="ok"
            )
        )
    )
    assert events == [
        ("schema", True),
        ("fields", True),
        ("evolve", NEW),
        ("record", True),
    ]
    assert set(calls["record"][-1].fields) == set(NAMES)
