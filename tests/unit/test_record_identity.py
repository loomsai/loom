"""Derived record identity: canonicalisation per field kind,
a stable key, parity with the stored record, and no repair of missing identity. A kind's
record is its writer's own, restated whole, and an experiment record keeps its assessment
id while its result and evidence do."""

from __future__ import annotations

import asyncio
import json
from datetime import datetime
from typing import Any
from unittest.mock import patch

import pytest

from server.memory.domain.record_identity import canonical_record_key, canonical_value, is_name_like


def test_name_like_fields_agree_across_articles_possessives_case_and_separators() -> None:
    assert (
        is_name_like("name") and is_name_like("vendor_name") and not is_name_like("invoice_number")
    )
    variants = ["The Vendor's Name", "vendor name", "Vendor-Name", "  vendor_name ", "Véndor Name"]
    assert {canonical_value("name", v) for v in variants} == {"VENDOR_NAME"}


def test_other_fields_squash_to_alphanumerics_and_keep_digits() -> None:
    assert {
        canonical_value("invoice_number", v)
        for v in ["INV-2024/001", "inv 2024 001", "inv_2024_001"]
    } == {"inv2024001"}
    assert canonical_value("run", "run-1") != canonical_value("run", "run-2"), "digits survive"
    assert canonical_value("amount", 12.0) == "12" and canonical_value("amount", 12.5) == "125"
    assert canonical_value("tags", ["b", "A"]) == "a|b", "lists sort"
    assert canonical_value("x", None) == "" and canonical_value("x", "   ") == ""


def test_key_is_stable_prefixed_and_order_free() -> None:
    k1 = canonical_record_key(
        "invoice", {"invoice_number": "INV-2024/001", "vendor_name": "The Vendor's Name"}
    )
    k2 = canonical_record_key(
        "invoice", {"vendor_name": "vendor name", "invoice_number": "inv 2024 001"}
    )
    assert k1 == k2 and k1.startswith("invoice:") and len(k1) == len("invoice:") + 16
    assert (
        canonical_record_key(
            "receipt", {"invoice_number": "INV-2024/001", "vendor_name": "vendor name"}
        )
        != k1
    )


def test_empty_identity_is_rejected_not_repaired() -> None:
    with pytest.raises(ValueError):
        canonical_record_key("invoice", {"invoice_number": ""})
    with pytest.raises(ValueError):
        canonical_record_key("invoice", {"invoice_number": None})


def test_a_key_with_latin_letters_or_digits_is_unchanged() -> None:
    # Pinned: a stored record is found again only under the key it was written with.
    assert (
        canonical_record_key(
            "invoice", {"invoice_number": "INV-2024/001", "vendor_name": "The Vendor's Name"}
        )
        == "invoice:bef11f75f1b36a62"
    )
    assert canonical_value("scenario", "Выбор БД v2") == "v2", "the Latin form wins when it exists"
    # The documented limit: any a-z or 0-9 is the whole key, whatever else the value says.
    assert canonical_value("scenario", "30 дней") == canonical_value("scenario", "30 часов")


def test_text_without_latin_letters_keys_on_its_own_script() -> None:
    scenarios = ["Срок хранения журналов", "原始记录保留多久", "مدة الاحتفاظ بالسجلات", "किताब"]
    keys = [canonical_record_key("decision", {"scenario": s}) for s in scenarios]
    assert len(set(keys)) == len(scenarios), "each script gives its own key"
    assert keys == [canonical_record_key("decision", {"scenario": s}) for s in scenarios]
    assert canonical_value("scenario", "СРОК  хранения!") == canonical_value(
        "scenario", "срок хранения"
    ), "case, spacing and punctuation do not count"
    assert canonical_value("scenario", "किताब") == "किताब", "an Indic vowel sign stays"
    assert canonical_value("scenario", "보존") == "보존", "Hangul stays composed"
    assert canonical_value("scenario", "原始记录") != canonical_value("scenario", "原始纪录")
    for a, b in [("かぎ", "かき"), ("ไม่", "ไม้"), ("क्या", "कया"), ("كَتَبَ", "كتب")]:
        assert canonical_value("scenario", a) != canonical_value("scenario", b), "a mark counts"


def test_punctuation_alone_has_no_key() -> None:
    assert canonical_value("scenario", "?! … —") == ""
    assert canonical_value("scenario", "€$") == ""
    with pytest.raises(ValueError):
        canonical_record_key("decision", {"scenario": "?! … —"})


# --- handler: a caller-less write lands on the derived key and supersedes ----


class _CH:
    def __init__(self) -> None:
        self.executes: list[dict[str, Any]] = []
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []

    async def execute(self, sql, params=None):
        self.executes.append(params or {})

    async def insert(self, table, rows, settings=None):
        self.inserts.append((table, rows))

    async def query_one(self, sql, params=None):
        return None  # no active record for the key: nothing to fold onto


def _write(fields: dict[str, dict[str, Any]], memory_key: str = "") -> tuple[Any, _CH]:
    from server.memory.api.models_records import MemoryRecordWriteInput
    from server.memory.app import records as h

    ch = _CH()

    async def schema_by_name(org, ns, name):
        return {"schema_id": "11111111-1111-1111-1111-111111111111", "status": "active"}

    async def schema_fields(org, ns, schema):
        return [
            {
                "field_name": "invoice_number",
                "field_type": "string",
                "required": True,
                "identity": True,
                "enum_values": [],
            },
            {
                "field_name": "vendor_name",
                "field_type": "string",
                "required": False,
                "identity": True,
                "enum_values": [],
            },
            {
                "field_name": "total",
                "field_type": "number",
                "required": False,
                "identity": False,
                "enum_values": [],
            },
        ]

    inp = MemoryRecordWriteInput(
        org="o",
        namespace="n",
        schema_name="invoice",
        memory_key=memory_key,
        fields={k: v for k, v in fields.items()},
    )
    with (
        patch.object(h, "_schema_by_name", new=schema_by_name),
        patch.object(h, "_schema_fields", new=schema_fields),
        patch.object(h, "get_client", return_value=ch),
    ):
        out = asyncio.run(h.handle_memory_record_write(inp))
    return out, ch


def test_write_without_key_derives_it_and_supersedes_on_it() -> None:
    out, ch = _write(
        {
            "invoice_number": {"value": "INV-2024/001"},
            "vendor_name": {"value": "The Vendor's Name"},
            "total": {"value": 12.5},
        }
    )
    assert out.key_source == "identity" and out.memory_key.startswith("invoice:")
    assert ch.executes and ch.executes[0]["key"] == out.memory_key, (
        "supersede query runs on the derived key"
    )
    assert (
        ch.inserts[0][0] == "loom.memory_records"
        and ch.inserts[0][1][0]["memory_key"] == out.memory_key
    )
    again, _ = _write(
        {"invoice_number": {"value": "inv 2024 001"}, "vendor_name": {"value": "vendor name"}}
    )
    assert again.memory_key == out.memory_key, (
        "a second extraction of the same invoice lands on the same key"
    )


def test_caller_key_wins_and_missing_identity_is_rejected() -> None:
    out, _ = _write(
        {"invoice_number": {"value": "X"}, "vendor_name": {"value": "Y"}}, memory_key="mine"
    )
    assert out.key_source == "caller" and out.memory_key == "mine"
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as ei:
        _write({"invoice_number": {"value": "X"}, "vendor_name": {"state": "unknown"}})
    assert ei.value.detail["code"] == "MISSING_IDENTITY_FIELD" and ei.value.detail["fields"] == [
        "vendor_name"
    ]


def test_an_identity_value_of_punctuation_alone_is_a_missing_identity() -> None:
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as ei:
        _write({"invoice_number": {"value": "X"}, "vendor_name": {"value": "  "}})
    assert ei.value.status_code == 400 and ei.value.detail["fields"] == ["vendor_name"]
    with pytest.raises(HTTPException) as ei:
        _write({"invoice_number": {"value": "#/-"}, "vendor_name": {"value": "Y"}})
    assert ei.value.detail["code"] == "MISSING_IDENTITY_FIELD"
    assert ei.value.detail["fields"] == ["invoice_number"]
    # A combining mark or a spacing vowel sign alone has no letter or digit to key on.
    for marks in ["\u0301", "ा"]:
        with pytest.raises(HTTPException) as ei:
            _write({"invoice_number": {"value": marks}, "vendor_name": {"value": "Y"}})
        assert ei.value.status_code == 400 and ei.value.detail["fields"] == ["invoice_number"]
    out, _ = _write({"invoice_number": {"value": "٣٤٥"}, "vendor_name": {"value": "Вектор"}})
    other, _ = _write({"invoice_number": {"value": "счёт"}, "vendor_name": {"value": "Вектор"}})
    assert out.key_source == "identity" and out.memory_key.startswith("invoice:")
    assert other.memory_key != out.memory_key


# --- a kind's record is its writer's own, restated whole ----------------------------------


# When each held record was written.
WRITTEN = datetime(2026, 12, 14, 9, 30, 0)


class _KindCH(_CH):
    """Holds each writer's active record at the key, by (agent, user_id, session_id), all
    written at WRITTEN."""

    def __init__(self, records: dict[tuple[str, str, str], dict[str, Any]]) -> None:
        super().__init__()
        self.records = records
        self.reads: list[dict[str, Any]] = []

    async def query_one(self, sql, params=None):
        p = params or {}
        self.reads.append(p)
        if "agent" not in p:  # key-wide: the newest record of any writer
            found = next(iter(self.records.values()), None)
        else:
            found = self.records.get((p["agent"], p["user_id"], p["session_id"]))
        if found is None:
            return None
        return {
            "rid": "rec-0",
            "mid": None,
            "record_json": json.dumps(found),
            "created_at": WRITTEN,
        }


def _kind_write(
    schema: str, agent: str, fields: dict[str, Any], ch: _KindCH, fields_of: list[str]
) -> Any:
    from server.memory.api.models_records import MemoryRecordWriteInput
    from server.memory.app import records as h

    async def schema_by_name(org, ns, name):
        return {"schema_id": "11111111-1111-1111-1111-111111111111", "status": "active"}

    async def schema_fields(org, ns, sid):
        return [
            {"field_name": n, "field_type": "string", "required": False, "enum_values": []}
            for n in fields_of
        ]

    inp = MemoryRecordWriteInput(
        org="o",
        namespace="n",
        schema_name=schema,
        memory_key="hyp:x",
        agent=agent,
        fields={k: {"value": v} if v else {"state": "absent"} for k, v in fields.items()},
    )
    with (
        patch.object(h, "_schema_by_name", new=schema_by_name),
        patch.object(h, "_schema_fields", new=schema_fields),
        patch.object(h, "get_client", return_value=ch),
    ):
        return asyncio.run(h.handle_memory_record_write(inp))


HYP_FIELDS = ["name", "claim", "rationale", "stated_status"]
STATED = ["stated_status", "stated_at", "stated_by"]


def test_a_kind_record_never_carries_another_identitys_fields() -> None:
    a = {"name": "x", "claim": "A's claim", "rationale": "A's reason", "stated_status": "refuted"}
    ch = _KindCH({("agent-a", "-", "-"): a})
    out = _kind_write("hypothesis", "agent-b", {"name": "x", "claim": "B's claim"}, ch, HYP_FIELDS)
    # B's write read and closed only B's records, of which there were none.
    assert ch.reads[0]["agent"] == "agent-b" and out.superseded_record_id == ""
    assert ch.executes[0]["agent"] == "agent-b"
    stored = ch.inserts[0][1][0]
    assert (stored["identity_agent"], stored["record_json"]) == (
        "agent-b",
        '{"claim": "B\'s claim", "name": "x"}',
    )


def test_a_re_record_clears_an_emptied_field() -> None:
    mine = {"name": "x", "claim": "c", "rationale": "old reason", "stated_status": "open"}
    ch = _KindCH({("agent-a", "-", "-"): mine})
    out = _kind_write(
        "hypothesis", "agent-a", {"name": "x", "claim": "c", "rationale": ""}, ch, HYP_FIELDS
    )
    assert out.superseded_record_id == "rec-0" and out.fold["filled_from_prior"] == []
    stored = json.loads(ch.inserts[0][1][0]["record_json"])
    # The writer's stated status is kept: only hypothesis.record states one.
    assert stored == {"name": "x", "claim": "c", "rationale": None, "stated_status": "open"}


@pytest.mark.parametrize(
    ("stated_at", "kept_at"),
    [
        ("2026-12-14T09:29:12.250000+00:00", "2026-12-14T09:29:12.250000+00:00"),
        # A later time, or one that does not parse, an older build's write could store:
        # kept as the end of the second its record was written, as a status read takes it.
        ("2099-01-01T00:00:00+00:00", "2026-12-14T09:30:00.999999+00:00"),
        ("soon", "2026-12-14T09:30:00.999999+00:00"),
    ],
)
def test_a_record_write_keeps_the_writers_stated_status(stated_at: str, kept_at: str) -> None:
    prior = {"name": "x", "claim": "c", "stated_status": "refuted", "stated_by": "user:maya"}
    ch = _KindCH({("agent-a", "-", "-"): {**prior, "stated_at": stated_at}})
    out = _kind_write(
        "hypothesis", "agent-a", {"name": "x", "claim": "c2"}, ch, [*HYP_FIELDS, *STATED[1:]]
    )
    kept = {"stated_status": "refuted", "stated_at": kept_at, "stated_by": "user:maya"}
    assert out.superseded_record_id == "rec-0"
    stored = json.loads(ch.inserts[0][1][0]["record_json"])
    assert stored == {"name": "x", "claim": "c2", **kept}
    fields = {r["field_name"]: r["value_string"] for r in ch.inserts[1][1]}
    assert {n: fields[n] for n in STATED} == kept


def test_a_stated_status_is_kept_only_from_the_writers_own_record() -> None:
    other = {"name": "x", "claim": "c", "stated_status": "refuted", "stated_by": "user:maya"}
    ch = _KindCH({("agent-a", "-", "-"): other})
    _kind_write("hypothesis", "agent-b", {"name": "x", "claim": "c"}, ch, [*HYP_FIELDS, *STATED])
    assert json.loads(ch.inserts[0][1][0]["record_json"]) == {"name": "x", "claim": "c"}


@pytest.mark.parametrize("named", STATED)
def test_memory_record_write_refuses_a_hypothesis_records_stated_status(named: str) -> None:
    from server.core.errors import ValidationError

    ch = _KindCH({})
    fields = {"name": "x", "claim": "c", named: "2099-01-01T00:00:00+00:00"}
    with pytest.raises(ValidationError) as e:
        _kind_write("hypothesis", "agent-a", fields, ch, [*HYP_FIELDS, *STATED[1:]])
    assert e.value.status_code == 422
    assert (e.value.extra["reason"], e.value.extra["field"]) == ("field_not_allowed", named)
    # Named empty too: the record would restate it.
    with pytest.raises(ValidationError):
        _kind_write("hypothesis", "agent-a", {**fields, named: ""}, ch, HYP_FIELDS)
    assert ch.reads == ch.executes == ch.inserts == []
    # Another schema's field of that name is the caller's.
    out = _kind_write("incident", "agent-a", {named: "2099-01-01"}, ch, [named])
    assert out.record_id and named in ch.inserts[0][1][0]["record_json"]


EXP_FIELDS = ["name", "tried", "result", "evidence_refs", "assessment_id"]
EXP_RECORD = {"name": "x", "tried": "replay", "result": "p99 80 ms"}


@pytest.mark.parametrize(
    ("fields", "kept"),
    [
        # Another field changed: the same assessment.
        ({**EXP_RECORD, "tried": "replay at 2,000 rps"}, True),
        # Another result, or new evidence behind it: a new assessment.
        ({**EXP_RECORD, "result": "p99 95 ms"}, False),
        ({**EXP_RECORD, "evidence_refs": "run-8"}, False),
    ],
)
def test_an_experiment_record_keeps_its_assessment_while_its_result_does(
    fields: dict[str, Any], kept: bool
) -> None:
    ch = _KindCH({("agent-a", "-", "-"): {**EXP_RECORD, "assessment_id": "a-1"}})
    out = _kind_write("experiment", "agent-a", fields, ch, EXP_FIELDS)
    aid = json.loads(ch.inserts[0][1][0]["record_json"])["assessment_id"]
    # A new one is opaque: no function of the text, which only the record holds.
    assert aid == "a-1" if kept else len(aid) == 32
    assert out._fields["assessment_id"] == aid
    assert {r["field_name"]: r["value_string"] for r in ch.inserts[1][1]}["assessment_id"] == aid


def test_an_experiment_record_with_no_assessment_before_gets_a_new_one() -> None:
    for held in ({}, {("agent-a", "-", "-"): EXP_RECORD}):
        out = _kind_write("experiment", "agent-a", EXP_RECORD, _KindCH(held), EXP_FIELDS)
        assert len(out._fields["assessment_id"]) == 32
    # A schema registered by hand without the field holds none.
    ch = _KindCH({})
    _kind_write("experiment", "agent-a", EXP_RECORD, ch, EXP_FIELDS[:-1])
    assert "assessment_id" not in json.loads(ch.inserts[0][1][0]["record_json"])


def test_memory_record_write_refuses_an_experiments_assessment_id() -> None:
    from server.core.errors import ValidationError

    ch = _KindCH({})
    with pytest.raises(ValidationError) as e:
        _kind_write("experiment", "agent-a", {**EXP_RECORD, "assessment_id": "a-1"}, ch, EXP_FIELDS)
    assert (e.value.extra["reason"], e.value.extra["field"]) == (
        "field_not_allowed",
        "assessment_id",
    )
    assert ch.inserts == []


def test_a_decision_record_still_supersedes_key_wide() -> None:
    ch = _KindCH({("agent-a", "-", "-"): {"outcome": "rollback"}})
    out = _kind_write("decision", "agent-b", {"outcome": "hotfix"}, ch, ["outcome"])
    assert "agent" not in ch.reads[0] and "agent" not in ch.executes[0]
    assert out.superseded_record_id == "rec-0"
