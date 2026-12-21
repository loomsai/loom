"""Schema-grounded memory-record handlers — memory_schema.* + memory.record.*."""

from __future__ import annotations

import json
import logging
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime
from enum import Enum
from typing import Any, Final, Literal

from fastapi import HTTPException

from server.core import pg, pg_lease
from server.core.ch import caller_shaped, get_client
from server.core.datetimes import naive_utc_now, utc_now
from server.core.errors import ValidationError
from server.core.past_time import resolve_instants
from server.memory.api.models_records import (
    MemoryRecordConflictRow,
    MemoryRecordConflictsInput,
    MemoryRecordConflictsOutput,
    MemoryRecordHistoryInput,
    MemoryRecordHistoryOutput,
    MemoryRecordQueryInput,
    MemoryRecordQueryOutput,
    MemoryRecordRow,
    MemoryRecordWriteInput,
    MemoryRecordWriteOutput,
    MemorySchemaDecisionInput,
    MemorySchemaDecisionOutput,
    MemorySchemaListInput,
    MemorySchemaListOutput,
    MemorySchemaRegisterInput,
    MemorySchemaRegisterOutput,
    MemorySchemaSummary,
    RecordFieldInput,
    SchemaFieldInput,
    SchemaFieldOutput,
)
from server.memory.app import record_publish
from server.memory.app.decisions import parse_record_json
from server.memory.app.past_time_records import query_at
from server.memory.domain import record_constraints
from server.memory.domain.record_kinds import (
    ASSESSED_FIELDS,
    ASSESSMENT,
    KINDS,
    NON_DECISION_KINDS,
    STATED_FIELDS,
    writer_assessment,
)
from server.memory.domain.record_values import FIELD_RE, _check_record_fields, coerce_record_value
from server.memory.store import (
    ActiveRecord,
    active_record,
    next_version,
    pg_records,
    record_rewrites,
    record_schemas,
    supersede_active_record,
)
from server.memory.store.record_query import _build_record_query, active_record_tally

log = logging.getLogger(__name__)

_FIELD_TYPES = {"string", "number", "integer", "boolean"}


def _validate_schema_fields(fields: list[SchemaFieldInput]) -> None:
    seen: set[str] = set()
    for field in fields:
        if not FIELD_RE.match(field.name):
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "BAD_FIELD_NAME",
                    "message": f"invalid field name {field.name!r}",
                },
            )
        if field.name in seen:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "DUPLICATE_FIELD",
                    "message": f"duplicate field {field.name!r}",
                },
            )
        seen.add(field.name)
        if field.enum_values and field.type != "string":
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "BAD_ENUM_FIELD",
                    "message": "enum_values are supported only for string fields",
                },
            )
        reason = record_constraints.validate_shape(
            field.name, field.type, record_constraints.from_field(field)
        )
        if reason:
            raise HTTPException(
                status_code=400,
                detail={"code": "BAD_CONSTRAINT", "message": reason, "field": field.name},
            )


async def _schema_by_name(org: str, namespace: str, name: str) -> dict[str, Any] | None:
    return await record_schemas.by_name(org, namespace, name)


async def _schema_fields(org: str, namespace: str, schema: dict[str, Any]) -> list[dict[str, Any]]:
    """The fields of `schema`, a row `_schema_by_name` returned."""
    return await record_schemas.fields(org, namespace, schema)


def _stamped_author(body_value: str) -> str:
    """Who wrote the schema: the writing principal as `writer_actor` stamps
    every memory row (`human:` / `process:` + subject). The body's value
    counts only with no principal and no pipeline stage to stamp."""
    from server.memory.app.provenance import writer_actor

    return writer_actor(fallback=body_value)


async def handle_memory_schema_register(
    input: MemorySchemaRegisterInput,
) -> MemorySchemaRegisterOutput:
    schema, field_rows = _schema_rows(input)
    await record_schemas.register(schema, field_rows)
    return _registered(input, schema)


def _schema_rows(input: MemorySchemaRegisterInput) -> record_schemas.SchemaRows:
    """The schema's `loom.memory_schemas` row under a new schema id, and its field rows;
    400 on a field it cannot have."""
    _validate_schema_fields(input.fields)
    now = naive_utc_now()
    schema_id = str(uuid.uuid4())
    version = next_version()
    schema = {
        "schema_id": schema_id,
        "org": input.org,
        "namespace": input.namespace,
        "name": input.name,
        "description": input.description,
        "status": input.status,
        "version": version,
        "created_at": now,
        "created_by": _stamped_author(input.created_by),
        "tombstoned_at": None,
    }
    fields = _field_rows(
        input.org, input.namespace, schema_id, input.fields, version=version, now=now
    )
    return schema, fields


def _registered(
    input: MemorySchemaRegisterInput, schema: dict[str, Any]
) -> MemorySchemaRegisterOutput:
    return MemorySchemaRegisterOutput(
        schema_id=str(schema["schema_id"]),
        name=input.name,
        field_count=len(input.fields),
        status=str(schema["status"]),
    )


def _field_rows(
    org: str,
    namespace: str,
    schema_id: str,
    fields: list[SchemaFieldInput],
    *,
    version: int,
    now: datetime,
) -> list[dict[str, Any]]:
    """One `loom.memory_schema_fields` row per field of the schema `schema_id`."""
    return [
        {
            "org": org,
            "namespace": namespace,
            "schema_id": schema_id,
            "field_name": field.name,
            "field_type": field.type,
            "required": field.required,
            "identity": field.identity,
            "enum_values": list(field.enum_values),
            "constraints": record_constraints.dumps(record_constraints.from_field(field)),
            "description": field.description,
            "version": version,
            "created_at": now,
            "tombstoned_at": None,
        }
        for field in fields
    ]


async def add_schema_fields(
    org: str, namespace: str, schema: dict[str, Any], fields: list[SchemaFieldInput]
) -> int:
    """Add `fields` to `schema`, a row `_schema_by_name` returned; how many were written.
    A schema in use only gains optional fields, since a writer of a build that predates
    them leaves them out: ValueError for a required or identity field. Two concurrent calls
    keep both: ClickHouse folds a field name written twice, and Postgres appends under the
    schema row's lock."""
    refused = [f.name for f in fields if f.required or f.identity]
    if refused:
        raise ValueError(f"a schema in use gains optional fields only: {refused}")
    if not fields:
        return 0
    schema_id = str(schema["schema_id"])
    rows = _field_rows(
        org, namespace, schema_id, fields, version=next_version(), now=naive_utc_now()
    )
    return await record_schemas.add_fields(org, namespace, schema, rows)


async def handle_memory_schema_list(
    input: MemorySchemaListInput,
) -> MemorySchemaListOutput:
    """List a namespace's record schemas, active ones only unless `include_proposed`."""

    rows = await record_schemas.namespace_schemas(
        input.org, input.namespace, include_proposed=input.include_proposed, limit=input.limit
    )
    schemas: list[MemorySchemaSummary] = []
    for row in rows:
        schemas.append(
            MemorySchemaSummary(
                schema_id=str(row["schema_id"]),
                name=str(row["name"]),
                description=str(row.get("description") or ""),
                status=str(row.get("status") or "active"),
                fields=[
                    SchemaFieldOutput(
                        name=str(f["field_name"]),
                        type=str(f["field_type"]),
                        required=bool(f.get("required")),
                        identity=bool(f.get("identity")),
                        enum_values=list(f.get("enum_values") or []),
                        constraints=record_constraints.loads(f.get("constraints")),
                        description=str(f.get("description") or ""),
                    )
                    for f in row["fields"]
                ],
            )
        )
    return MemorySchemaListOutput(schemas=schemas)


async def handle_memory_schema_propose(
    input: MemorySchemaRegisterInput,
) -> MemorySchemaRegisterOutput:
    """Register a record schema as `proposed`, for an admin to approve or reject.

    memory_schemas is keyed by (org, namespace, name) under ReplacingMergeTree(version),
    so a proposal under the name of an active schema would replace it: a writer's
    proposal would demote an admin-registered schema (record writes then answer
    SCHEMA_NOT_FOUND) and approving it would activate the writer's fields. Refused (409);
    an admin changes an active schema with memory_schema.register."""
    proposal = input.model_copy(update={"status": "proposed"})
    written = await record_schemas.propose(
        input.org, input.namespace, input.name, lambda: _schema_rows(proposal)
    )
    if written is None:
        raise HTTPException(
            status_code=409,
            detail={
                "code": "SCHEMA_ACTIVE",
                "message": (
                    f"record schema {input.name!r} is active in {input.namespace}; propose "
                    "under another name, or ask an admin to register the change"
                ),
            },
        )
    return _registered(proposal, written[0])


async def handle_memory_schema_approve(
    input: MemorySchemaDecisionInput,
) -> MemorySchemaDecisionOutput:
    """Approve (make active) or reject a proposed record schema."""

    status = "active" if input.decision == "approve" else "rejected"
    updated = await record_schemas.approve(
        input.org,
        input.namespace,
        input.name,
        status=status,
        version=next_version(),
        created_by=_stamped_author(input.reviewed_by),
        now=naive_utc_now(),
    )
    if not updated:
        return MemorySchemaDecisionOutput(name=input.name, status="", updated=False)
    return MemorySchemaDecisionOutput(name=input.name, status=status, updated=True)


def _own(input: MemoryRecordWriteInput) -> tuple[str, str, str] | None:
    """The writer whose records alone a write reads and supersedes: the caller, for a
    requirement, hypothesis or experiment record, each its writer's own. None for any other
    schema, a decision's included, which keeps one record a key."""
    if input.schema_name not in NON_DECISION_KINDS:
        return None
    return (input.agent, input.user_id, input.session_id)


@dataclass(frozen=True)
class _RecordFold:
    """What folding an incoming record onto the key's active record produced."""

    record_json: dict[str, Any]
    fold_out: dict[str, Any]
    superseded_id: str
    conflict_rows: list[dict[str, Any]]
    filled_fields: list[str]
    # The superseded record's fields; None when there was none.
    prior_json: dict[str, Any] | None = None


def _record_key(
    input: MemoryRecordWriteInput, field_defs: list[dict[str, Any]]
) -> tuple[str, Literal["caller", "identity", "anonymous"]]:
    """The record's logical key and where it came from."""
    # Logical key: the caller's, else derived from the schema's identity fields. An identity
    # field without a concrete value is a rejection, never a repair: an invented key would
    # match nothing later.
    memory_key = input.memory_key
    key_source: Literal["caller", "identity", "anonymous"] = "caller" if memory_key else "anonymous"
    identity_names = [str(f["field_name"]) for f in field_defs if bool(f.get("identity"))]
    if not memory_key and identity_names:
        from server.memory.domain.record_identity import canonical_record_key, canonical_value

        # A value that canonicalises to "" (for a non-name field: punctuation, symbols or
        # marks alone) has nothing to key on.
        missing_identity = [
            n
            for n in identity_names
            if n not in input.fields
            or input.fields[n].state != "value"
            or not canonical_value(n, input.fields[n].value)
        ]
        if missing_identity:
            raise HTTPException(
                status_code=400,
                detail={
                    "code": "MISSING_IDENTITY_FIELD",
                    "message": (
                        f"identity fields need a concrete value for "
                        f"{input.schema_name!r}: {missing_identity}"
                    ),
                    "fields": missing_identity,
                },
            )
        memory_key = canonical_record_key(
            input.schema_name, {n: input.fields[n].value for n in identity_names}
        )
        key_source = "identity"
    return memory_key, key_source


def _keeping_stated(
    input: MemoryRecordWriteInput, prior: ActiveRecord, field_map: dict[str, dict[str, Any]]
) -> MemoryRecordWriteInput:
    """`input` with the status its writer stated in `prior` when it names none: only
    `hypothesis.record` states one, and a revision through either op keeps it. The stated
    time is the one a status read takes (`record_kinds.writer_assessment`), so keeping it
    never moves it later."""
    if not input.fields.keys().isdisjoint(STATED_FIELDS):
        return input
    told = writer_assessment(prior.record_json, prior.created_at)
    if told is None:
        return input
    kept = {"stated_status": told.outcome, "stated_at": told.at.isoformat(), "stated_by": told.by}
    # A schema registered by hand under the name may lack a field the prior record holds.
    fields = {n: RecordFieldInput(value=v) for n, v in kept.items() if v and n in field_map}
    return input.model_copy(update={"fields": {**input.fields, **fields}})


def _with_assessment(
    input: MemoryRecordWriteInput, prior: ActiveRecord | None
) -> MemoryRecordWriteInput:
    """`input`, an experiment record, with its assessment id: the one its writer's active
    record (`prior`) holds while the result and evidence references are unchanged, else a
    new one. The evidence edges `experiment.record` writes name it, so they tell which
    result they assert without holding it."""
    try:
        before = json.loads(prior.record_json or "{}") if prior else {}
    except json.JSONDecodeError:
        before = {}
    given = {name: input.fields.get(name) for name in ASSESSED_FIELDS}
    unchanged = all(
        ((f.value if f else None) or "") == (before.get(name) or "") for name, f in given.items()
    )
    kept = before.get(ASSESSMENT) if unchanged else None
    assessed = RecordFieldInput(value=kept or uuid.uuid4().hex)
    return input.model_copy(update={"fields": {**input.fields, ASSESSMENT: assessed}})


def _fold_onto_active_record(
    input: MemoryRecordWriteInput,
    memory_key: str,
    prior_row: ActiveRecord | None,
    record_json: dict[str, Any],
    *,
    record_id: str,
    version: int,
    now: datetime,
) -> _RecordFold:
    """Field-level fold onto `prior_row`, the active record for this key: an empty incoming
    field keeps the survivor's value, spelling variants are agreement, lists union, and a
    real disagreement is recorded with both values before the incoming one wins. A record
    of a kind (decision, requirement, hypothesis, experiment) keeps nothing of the
    survivor, which for a requirement, hypothesis or experiment is its own writer's
    record."""
    if prior_row is None:
        return _RecordFold(record_json, {}, "", [], [])
    from server.memory.domain.record_fold import fold, restate

    try:
        prior_json = json.loads(prior_row.record_json or "{}")
    except json.JSONDecodeError:
        prior_json = {}
    # A kind's record is one writer's statement, and a decision's survivor may be another
    # writer's: keeping its fields would serve them past their writer's delete, and an
    # emptied field could never clear.
    combine = restate if input.schema_name in KINDS else fold
    result = combine(prior_json, record_json)
    conflict_rows = [
        {
            "org": input.org,
            "namespace": input.namespace,
            "schema_name": input.schema_name,
            "memory_key": memory_key,
            "field_name": str(c["field"]),
            "prior_value": json.dumps(c["prior"], default=str),
            "incoming_value": json.dumps(c["incoming"], default=str),
            "prior_record_id": prior_row.record_id,
            "incoming_record_id": record_id,
            "prior_memory_id": prior_row.memory_id,
            "incoming_memory_id": input.memory_id,
            "detected_at": now,
            "resolved_at": None,
            "version": version,
            "tombstoned_at": None,
        }
        for c in result.changed
    ]
    return _RecordFold(
        result.merged,
        result.as_dict(),
        prior_row.record_id,
        conflict_rows,
        list(result.filled_from_prior),
        prior_json,
    )


def _record_field_rows(
    input: MemoryRecordWriteInput,
    field_map: dict[str, dict[str, Any]],
    *,
    record_id: str,
    version: int,
    now: datetime,
) -> list[dict[str, Any]]:
    """One typed memory_record_fields row per incoming field."""
    rows: list[dict[str, Any]] = []
    for field_name, field in input.fields.items():
        field_def = field_map[field_name]
        field_type = str(field_def.get("field_type") or "string")
        if field_type not in _FIELD_TYPES:
            field_type = "string"
        value_string, value_number, value_bool = coerce_record_value(
            field.value,
            field_type,
            field_name=field_name,
            enum_values=list(field_def.get("enum_values") or []),
            state=field.state,
            constraints=record_constraints.loads(field_def.get("constraints")),
        )
        rows.append(
            {
                "org": input.org,
                "namespace": input.namespace,
                "schema_name": input.schema_name,
                "record_id": record_id,
                "field_name": field_name,
                "field_type": field_type,
                "value_string": value_string,
                "value_number": value_number,
                "value_bool": value_bool,
                "value_state": field.state,
                "evidence_id": field.evidence_id,
                "version": version,
                "created_at": now,
                "tombstoned_at": None,
            }
        )
    return rows


async def _carry_folded_fields(
    input: MemoryRecordWriteInput,
    rows: list[dict[str, Any]],
    fold: _RecordFold,
    *,
    record_id: str,
    version: int,
    now: datetime,
) -> list[dict[str, Any]]:
    """`rows` plus the field rows the fold kept from the superseded record."""
    filled_fields, superseded_id = fold.filled_fields, fold.superseded_id
    # Fields the fold kept from the predecessor need field rows under the
    # new record_id too, or a predicate on them would miss this record.
    if filled_fields and superseded_id:
        carried = await get_client().query_all(
            """
            SELECT field_name, field_type, value_string, value_number, value_bool,
                   value_state, evidence_id
            FROM loom.memory_record_fields FINAL
            WHERE org = {org:String} AND namespace = {ns:String}
              AND record_id = {rid:UUID} AND field_name IN {names:Array(String)}
              AND tombstoned_at IS NULL
            """,
            {"org": input.org, "ns": input.namespace, "rid": superseded_id, "names": filled_fields},
        )
        rows = _with_carried(input, rows, carried, record_id=record_id, version=version, now=now)
    return rows


def _with_carried(
    input: MemoryRecordWriteInput,
    rows: list[dict[str, Any]],
    carried: Iterable[Mapping[str, Any]],
    *,
    record_id: str,
    version: int,
    now: datetime,
) -> list[dict[str, Any]]:
    """`rows` with the `carried` field rows of the superseded record under `record_id`."""
    present = {str(r["field_name"]) for r in rows}
    for c in carried:
        if str(c["field_name"]) in present:
            # the incoming row exists but is empty: replace it with the kept value
            rows = [r for r in rows if r["field_name"] != str(c["field_name"])]
        rows.append(
            {
                "org": input.org,
                "namespace": input.namespace,
                "schema_name": input.schema_name,
                "record_id": record_id,
                "field_name": str(c["field_name"]),
                "field_type": str(c["field_type"]),
                "value_string": c.get("value_string"),
                "value_number": c.get("value_number"),
                "value_bool": c.get("value_bool"),
                "value_state": str(c.get("value_state") or "value"),
                "evidence_id": c.get("evidence_id"),
                "version": version,
                "created_at": now,
                "tombstoned_at": None,
            }
        )
    return rows


async def handle_memory_record_write(
    input: MemoryRecordWriteInput,
) -> MemoryRecordWriteOutput:
    """`memory.record.write`: `write_record`, except that a hypothesis record naming its
    stated status is refused. That status is `hypothesis.record`'s alone, stamped with the
    server's time and the caller's actor from its token, and it outranks every earlier
    experiment; the record keeps the one its writer stated."""
    if input.schema_name == KINDS["hypothesis"].schema and (
        named := [f for f in STATED_FIELDS if f in input.fields]
    ):
        raise ValidationError(
            "stated_status, stated_at and stated_by are set by hypothesis.record",
            reason="field_not_allowed",
            field=named[0],
        )
    if input.schema_name == KINDS["experiment"].schema and ASSESSMENT in input.fields:
        raise ValidationError(
            f"{ASSESSMENT} is set by the server", reason="field_not_allowed", field=ASSESSMENT
        )
    return await write_record(input)


async def write_record(
    input: MemoryRecordWriteInput,
    *,
    retire_unless_live: bool = False,
    raise_pending: bool = True,
) -> MemoryRecordWriteOutput:
    """Write a record of an active schema over the key's active record (its writer's own,
    for a requirement, hypothesis or experiment), any field the schema holds. A hypothesis
    record that names no stated field keeps its writer's stated status.

    Under Postgres the write is one transaction on the key's head (`_write_in_postgres`),
    and both flags apply there alone. `retire_unless_live` retires the record in that
    transaction when its writer has no live row of the kind at the key, which the output's
    `_retired` says; the decision and kind record ops set it, since they write the record
    after their row. A send that fails after the commit raises PublicationPending, unless
    `raise_pending` is False: then the write answers its record and the publish loop sends
    the job."""
    schema_id, field_defs, field_map = await _active_schema(
        input.org, input.namespace, input.schema_name
    )
    _check_record_fields(input, field_defs, field_map)

    memory_key, key_source = _record_key(input, field_defs)
    if pg.enabled():
        return await _write_in_postgres(
            input,
            schema_id=schema_id,
            field_map=field_map,
            memory_key=memory_key,
            key_source=key_source,
            retire_unless_live=retire_unless_live,
            raise_pending=raise_pending,
        )

    ch = get_client()
    prior = (
        await active_record(
            input.org,
            input.namespace,
            input.schema_name,
            memory_key,
            identity=_own(input),
            ch=ch,
        )
        if memory_key
        else None
    )
    input = _over_prior(input, prior, field_map)
    record_id = str(uuid.uuid4())
    now = naive_utc_now()
    version = next_version()

    record_json = _record_json(input)
    fold = _fold_onto_active_record(
        input, memory_key, prior, record_json, record_id=record_id, version=version, now=now
    )
    record_json = fold.record_json
    # Supersede prior active state for this logical key before inserting: every
    # write mints a fresh record_id, so without this two writes for the same
    # memory_key both stay 'active'. Close the prior validity interval
    # (valid_to := new fact's valid_at, or now() when world-time is unknown) so
    # as-of reads still see it.
    if memory_key:
        await supersede_active_record(
            input.org,
            input.namespace,
            input.schema_name,
            memory_key,
            close_at=input.valid_at or now,
            version=version,
            now=now,
            identity=_own(input),
            ch=ch,
        )

    await get_client().insert(
        "loom.memory_records",
        [
            _record_row(
                input,
                schema_id=schema_id,
                memory_key=memory_key,
                record_id=record_id,
                record_json=record_json,
                status="active",
                version=version,
                now=now,
            )
        ],
    )
    rows = _record_field_rows(input, field_map, record_id=record_id, version=version, now=now)
    rows = await _carry_folded_fields(
        input, rows, fold, record_id=record_id, version=version, now=now
    )
    await get_client().insert("loom.memory_record_fields", rows)
    if fold.conflict_rows:
        await get_client().insert("loom.memory_record_conflicts", fold.conflict_rows)
    return _write_output(
        fold,
        record_id=record_id,
        field_count=len(rows),
        memory_key=memory_key,
        key_source=key_source,
    )


def _write_output(
    fold: _RecordFold,
    *,
    record_id: str,
    field_count: int,
    memory_key: str,
    key_source: Literal["caller", "identity", "anonymous"],
) -> MemoryRecordWriteOutput:
    """What a record write answers, in either mode."""
    out = MemoryRecordWriteOutput(
        record_id=record_id,
        field_count=field_count,
        memory_key=memory_key,
        key_source=key_source,
        fold=fold.fold_out,
        superseded_record_id=fold.superseded_id,
        conflicts=len(fold.conflict_rows),
    )
    out._fields, out._prior_fields = fold.record_json, fold.prior_json
    return out


def _over_prior(
    input: MemoryRecordWriteInput, prior: ActiveRecord | None, field_map: dict[str, dict[str, Any]]
) -> MemoryRecordWriteInput:
    """`input` with what its writer's `prior` record keeps: a hypothesis's stated status,
    and an experiment's assessment id."""
    if prior is not None and input.schema_name == KINDS["hypothesis"].schema:
        input = _keeping_stated(input, prior, field_map)
    # A schema registered by hand under the name may lack the field, which a record op
    # adds first (`kind_records.ensure_kind_schema`) but memory.record.write does not.
    if input.schema_name == KINDS["experiment"].schema and ASSESSMENT in field_map:
        input = _with_assessment(input, prior)
    return input


def _record_json(input: MemoryRecordWriteInput) -> dict[str, Any]:
    return {
        name: (field.value if isinstance(field, RecordFieldInput) else field)
        for name, field in input.fields.items()
    }


async def _write_in_postgres(
    input: MemoryRecordWriteInput,
    *,
    schema_id: str,
    field_map: dict[str, dict[str, Any]],
    memory_key: str,
    key_source: Literal["caller", "identity", "anonymous"],
    retire_unless_live: bool,
    raise_pending: bool,
) -> MemoryRecordWriteOutput:
    """The record write under Postgres. A keyed record is one transaction under the key's
    record lock (`pg_records.write`): the head it replaces read (its writer's own, for a
    requirement, hypothesis or experiment), what that head keeps (`_over_prior`) and the
    fold, in Python, then the head replaced; a record with no key commits its rows alone.
    Then the writer sends what the commit owes ClickHouse (`record_publish.send_held`). Once
    that send is in, the next memory.record.query sees the record; a write with
    `raise_pending` False also answers when the send failed, and the query finds the record
    once the publish loop has sent the job."""
    pg.refuse_unstorable(
        {
            "org": input.org,
            "namespace": input.namespace,
            "schema_name": input.schema_name,
            "memory_key": memory_key,
            "agent": input.agent,
            "user_id": input.user_id,
            "session_id": input.session_id,
        }
    )
    record_id = str(uuid.uuid4())
    now = naive_utc_now()

    def build(prior: pg_records.Prior | None, version: int) -> pg_records.Written:
        survivor = None
        if prior is not None:
            held = prior.record
            survivor = ActiveRecord(
                held["record_id"], held["memory_id"], held["record_json"], held["created_at"]
            )
        given = _over_prior(input, survivor, field_map)
        fold = _fold_onto_active_record(
            given,
            memory_key,
            survivor,
            _record_json(given),
            record_id=record_id,
            version=version,
            now=now,
        )
        rows = _record_field_rows(given, field_map, record_id=record_id, version=version, now=now)
        if prior is not None and fold.filled_fields:
            carried = [f for f in prior.fields if f["field_name"] in fold.filled_fields]
            rows = _with_carried(
                given, rows, carried, record_id=record_id, version=version, now=now
            )
        row = _record_row(
            given,
            schema_id=schema_id,
            memory_key=memory_key,
            record_id=record_id,
            record_json=fold.record_json,
            status="active",
            version=version,
            now=now,
        )
        return pg_records.Written(row, rows, fold.conflict_rows, fold)

    retired = False
    if memory_key:
        job, written, retired = await pg_records.write(
            build,
            org=input.org,
            namespace=input.namespace,
            schema_name=input.schema_name,
            memory_key=memory_key,
            writer=(input.agent, input.user_id, input.session_id),
            close_at=input.valid_at or now,
            now=now,
            retire_unless_live=retire_unless_live,
        )
    else:
        written = build(None, next_version())
        job = await pg_records.write_anonymous(written)
    try:
        await record_publish.send_held(job, record_id=record_id)
    except pg_lease.PublicationPending:
        if raise_pending:
            raise
    out = _write_output(
        written.made,
        record_id=record_id,
        field_count=len(written.fields),
        memory_key=memory_key,
        key_source=key_source,
    )
    out._retired = retired
    return out


def _record_row(
    input: MemoryRecordWriteInput,
    *,
    schema_id: str,
    memory_key: str,
    record_id: str,
    record_json: Mapping[str, Any],
    status: Literal["active", "superseded"],
    version: int,
    now: datetime,
) -> dict[str, Any]:
    """The `memory_records` row of a new record of `input`, with its validity."""
    return {
        "record_id": record_id,
        "org": input.org,
        "namespace": input.namespace,
        "schema_id": schema_id,
        "schema_name": input.schema_name,
        "memory_key": memory_key,
        "memory_id": input.memory_id,
        "identity_agent": input.agent,
        "user_id": input.user_id,
        "session_id": input.session_id,
        "record_json": json.dumps(record_json, sort_keys=True, default=str),
        "status": status,
        "valid_at": input.valid_at,
        "valid_to": input.valid_to,
        "version": version,
        "created_at": now,
        "updated_at": now,
        "tombstoned_at": None,
    }


async def write_closed_record(input: MemoryRecordWriteInput) -> str:
    """Insert a `superseded` record version beside the key's active one, with the input's
    validity and its field rows, at `next_version()`; it supersedes nothing. Its fields are
    checked as `write_record` checks them. A closed version lives in ClickHouse under
    either memory authority. Answers the record id."""
    schema_id, field_defs, field_map = await _active_schema(
        input.org, input.namespace, input.schema_name
    )
    _check_record_fields(input, field_defs, field_map)
    memory_key, _source = _record_key(input, field_defs)
    record_id = str(uuid.uuid4())
    now = naive_utc_now()
    version = next_version()
    record_json = {name: field.value for name, field in input.fields.items()}
    row = _record_row(
        input,
        schema_id=schema_id,
        memory_key=memory_key,
        record_id=record_id,
        record_json=record_json,
        status="superseded",
        version=version,
        now=now,
    )
    await get_client().insert("loom.memory_records", [row])
    rows = _record_field_rows(input, field_map, record_id=record_id, version=version, now=now)
    await get_client().insert("loom.memory_record_fields", rows)
    return record_id


async def _active_schema(
    org: str, namespace: str, name: str
) -> tuple[str, list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """The active schema `name`: its id, its fields and the fields by name; 404 when the
    namespace holds no active schema of that name."""
    schema = await _schema_by_name(org, namespace, name)
    if not schema or str(schema.get("status")) != "active":
        raise HTTPException(
            status_code=404,
            detail={"code": "SCHEMA_NOT_FOUND", "message": f"schema {name!r} not active"},
        )
    field_defs = await _schema_fields(org, namespace, schema)
    return str(schema["schema_id"]), field_defs, {str(f["field_name"]): f for f in field_defs}


class Unset(Enum):
    """A `RecordChange` value not given: the stored one is kept."""

    UNSET = "unset"


UNSET: Final = Unset.UNSET


@dataclass(frozen=True, slots=True)
class RecordChange:
    """One record rewritten in place by `restamp_records`: its whole new JSON, and the
    stored version the change was built from (None: the version the call reads). Unset,
    `valid_to` and `status` keep the stored values, `tombstoned_at` included; status
    `tombstoned` stamps `tombstoned_at`."""

    record_json: Mapping[str, Any]
    read_version: int | None = None
    valid_to: datetime | None | Unset = UNSET
    status: Literal["active", "superseded", "tombstoned"] | Unset = UNSET


class SecondActiveRecordError(ValueError):
    """A rewrite would leave a key two active records."""


def _empty(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _restamped_fields(
    record_json: Mapping[str, Any],
    stored: Mapping[str, record_rewrites.StoredField],
    field_map: Mapping[str, dict[str, Any]],
    *,
    scrub: bool,
) -> dict[str, RecordFieldInput]:
    """A rewritten record's field inputs: one for each schema field the new JSON or the
    stored rows hold. An empty value is `absent`, or `unknown` or `rejected` as stored; a
    value whose stored row holds it keeps its evidence id; a value that is not a scalar, as
    no record stores one, is refused. Without `scrub`, emptying a required field the record
    holds a value of is refused."""
    out: dict[str, RecordFieldInput] = {}
    for name in sorted((set(record_json) | set(stored)) & set(field_map)):
        value, held, spec = record_json.get(name), stored.get(name), field_map[name]
        if _empty(value):
            state: Literal["absent", "unknown", "rejected"] = "absent"
            if held is not None and held.value_state in ("unknown", "rejected"):
                state = "unknown" if held.value_state == "unknown" else "rejected"
            elif not scrub and spec.get("required") and held and held.value_state == "value":
                raise HTTPException(
                    status_code=400,
                    detail={
                        "code": "MISSING_REQUIRED_FIELD",
                        "message": f"required field {name!r} emptied",
                        "fields": [name],
                    },
                )
            out[name] = RecordFieldInput(state=state)
            continue
        if not isinstance(value, (str, int, float)):
            raise TypeError(f"field {name!r} of a rewritten record is a {type(value).__name__}")
        stored_as, _n, _b = coerce_record_value(
            value,
            str(spec.get("field_type") or "string"),
            field_name=name,
            enum_values=list(spec.get("enum_values") or []),
        )
        kept = (
            held
            if held and held.value_state == "value" and held.value_string == stored_as
            else None
        )
        out[name] = RecordFieldInput(value=value, evidence_id=kept.evidence_id if kept else None)
    return out


def _restamped(
    held: record_rewrites.StoredRecord, change: RecordChange, now: datetime
) -> record_rewrites.Restamp:
    """The values a rewrite of `held` writes."""
    status, tombstoned_at = held.status, held.row["tombstoned_at"]
    if change.status is not UNSET:
        status = change.status
        tombstoned_at = now if change.status == "tombstoned" else None
    return record_rewrites.Restamp(
        record_json=json.dumps(dict(change.record_json), sort_keys=True, default=str),
        status=status,
        valid_to=held.row["valid_to"] if change.valid_to is UNSET else change.valid_to,
        tombstoned_at=tombstoned_at,
    )


async def restamp_records(
    org: str,
    namespace: str,
    schema: str,
    memory_key: str,
    changes: Mapping[str, RecordChange],
    *,
    scrub: bool = False,
) -> int:
    """Rewrite records of one key in place: each record id of `changes` is read (any
    status) and written again with the same id at a version above the one read, with every
    field row at that version. Without `scrub` that insert is the whole write: both record
    tables serve the new row under FINAL and the record-time history keeps the earlier ones.
    With `scrub`, the erasure form, the rows of those records below the new version in the
    three record tables and the conflict rows naming them are then deleted, one statement
    per table for the call, and an emptied required field is written `absent`; without it,
    the write is checked as `write_record`'s. A change that makes a record active while
    another record of the key stays active is refused (`SecondActiveRecordError`). Under the
    Postgres authority the key's held head and the pending `record.publish` rows of the
    records are rewritten first, under the key's record lock, and a record the authority
    holds at another version than the one read, or made active while the head is a record
    the call leaves, is left (`pg_records.restamp_heads`). Answers the records rewritten:
    one stored at a version other than its change's `read_version`, or moved during the
    call, is left and logged, so its caller reads again. A call any of whose changes sets
    a status leaves every record when it leaves one: its insert lands only while every
    record still stands at the version read, judged in the one statement, so a swap of the
    active record never lands half over a write that landed before that statement.
    ClickHouse holds no lock of the key, so a writer that takes none, such as
    `decision.record`, can still land inside the statement, as it can between two writes
    of its own; a caller that sets a status serialises its writes of the key."""
    if not changes:
        return 0
    _schema_id, field_defs, field_map = await _active_schema(org, namespace, schema)
    stored, active, fields = await record_rewrites.stored(
        org, namespace, schema, memory_key, changes, field_map
    )
    todo = {
        rid: c
        for rid, c in changes.items()
        if rid in stored and c.read_version in (None, stored[rid].version)
    }
    swaps = any(c.status is not UNSET for c in changes.values())
    if swaps and len(todo) < len(changes):
        todo = {}  # a status change lands with the rest of its call or not at all
    now = naive_utc_now()
    values = {rid: _restamped(stored[rid], c, now) for rid, c in todo.items()}
    live = (active - set(values)) | {
        rid for rid, v in values.items() if v.status == "active" and v.tombstoned_at is None
    }
    if len(live) > 1 and any(c.status == "active" for c in todo.values()):
        raise SecondActiveRecordError(f"the key would hold {len(live)} active records")
    inputs = {
        rid: MemoryRecordWriteInput(
            org=org,
            namespace=namespace,
            schema_name=schema,
            memory_key=memory_key,
            fields=_restamped_fields(c.record_json, fields.get(rid, {}), field_map, scrub=scrub),
        )
        for rid, c in todo.items()
    }
    if not scrub:
        for rid, put in inputs.items():
            named = {n: RecordFieldInput() for n in todo[rid].record_json} | put.fields
            _check_record_fields(put.model_copy(update={"fields": named}), field_defs, field_map)
    read_versions = {rid: stored[rid].version for rid in values}
    version = max([next_version(), *(v + 1 for v in read_versions.values())])
    field_rows = {
        rid: _record_field_rows(put, field_map, record_id=rid, version=version, now=now)
        for rid, put in inputs.items()
    }
    if values and pg.enabled():
        rows = [
            {**stored[rid].row, **v._asdict(), "version": version, "updated_at": now}
            for rid, v in values.items()
        ]
        held = await pg_records.restamp_heads(
            org,
            namespace,
            schema,
            memory_key,
            rows,
            field_rows,
            read_versions,
            scrub=scrub,
            whole=swaps,
        )
        values = {rid: v for rid, v in values.items() if rid not in held.left}
        if scrub:
            await pg.wait_out(held.leases)
    landed = (
        await record_rewrites.restamp(
            org,
            namespace,
            schema,
            memory_key,
            values,
            read_versions,
            version=version,
            now=now,
            whole=swaps,
        )
        if values
        else set()
    )
    if landed:
        await get_client().insert(
            "loom.memory_record_fields", [r for rid in sorted(landed) for r in field_rows[rid]]
        )
    if scrub:
        await record_rewrites.delete_below(
            org,
            namespace,
            schema,
            memory_key,
            landed,
            _named_fields(field_map, (stored[rid].row["record_json"] for rid in landed)),
            version=version,
        )
    if left := len(changes) - len(landed):
        log.warning(
            "record rewrite left %d of %d records of key %s in namespace %s",
            left,
            len(changes),
            memory_key,
            namespace,
        )
    return len(landed)


def _named_fields(field_map: Mapping[str, Any], held: Iterable[str]) -> list[str]:
    """The field names records may hold rows of: the schema's, and every key of the
    records' stored JSON, which names a field a schema registered again under the name no
    longer holds."""
    names = set(field_map)
    for text in held:
        names.update(str(k) for k in parse_record_json(text))
    return sorted(names)


async def _records_by_ids(
    org: str,
    namespace: str,
    record_ids: list[str],
    *,
    history: bool = False,
    schema_name: str = "",
) -> list[MemoryRecordRow]:
    if not record_ids:
        return []
    if pg.enabled() and not history:
        return await _heads_by_ids(org, namespace, record_ids, schema_name)
    final = "" if history else "FINAL"
    # History reads the append-only mirror: loom.memory_records is a
    # ReplacingMergeTree(version), so once a merge runs it keeps only a
    # record's superseded row and the version that was active is gone. The
    # mirror can hold an exact replay of one version (its seed overlapping a
    # write), which LIMIT 1 BY folds.
    if history:
        source = "loom.memory_record_versions"
        order = "ORDER BY updated_at DESC, version DESC LIMIT 1 BY record_id, version"
        # Serves the tombstoned version a decision delete wrote; hides any other row with
        # tombstoned_at set.
        visible = "AND (status = 'tombstoned' OR tombstoned_at IS NULL)"
    else:
        source, order = "loom.memory_records FINAL", "ORDER BY updated_at DESC"
        visible = "AND tombstoned_at IS NULL"
    # `AS rid`/`AS mid`, never `AS record_id`/`AS memory_id`: a same-name
    # alias SHADOWS the column, so `record_id IN {ids:Array(UUID)}` would
    # compare the String alias against UUIDs and match nothing, so every hydration would
    # return [] (see server/code/store/index/edges.py live_edges_for_path).
    rec_rows = await get_client().query_all(
        f"""
        SELECT toString(record_id) AS rid, memory_key,
               toString(memory_id) AS mid, record_json, status, valid_at, valid_to
        FROM {source}
        WHERE org = {{org:String}}
          AND namespace = {{ns:String}}
          AND record_id IN {{ids:Array(UUID)}}
          {visible}
        {order}
        """,
        params={"org": org, "ns": namespace, "ids": record_ids},
    )
    field_rows = await get_client().query_all(
        f"""
        SELECT toString(record_id) AS rid, field_name, value_state
        FROM loom.memory_record_fields {final}
        WHERE org = {{org:String}}
          AND namespace = {{ns:String}}
          AND record_id IN {{ids:Array(UUID)}}
          AND tombstoned_at IS NULL
        """,
        params={"org": org, "ns": namespace, "ids": record_ids},
    )
    states: dict[str, dict[str, str]] = {}
    for row in field_rows:
        rec_id = str(row["rid"])
        states.setdefault(rec_id, {})[str(row["field_name"])] = str(row["value_state"])
    return [_record_out(row, states) for row in rec_rows]


# The records with no key among ids no head holds: one version each, which nothing
# supersedes or folds and an erasure deletes, so no FINAL; the sort-key prefix (org,
# namespace, schema_name, '') bounds the read.
_ANONYMOUS_RECORDS = """
SELECT toString(record_id) AS rid, memory_key, toString(memory_id) AS mid, record_json,
       status, valid_at, valid_to, updated_at
FROM loom.memory_records
WHERE org = {org:String} AND namespace = {ns:String} AND schema_name = {schema:String}
  AND memory_key = '' AND record_id IN {ids:Array(UUID)}
  AND status = 'active' AND tombstoned_at IS NULL
ORDER BY updated_at DESC
LIMIT 1 BY record_id"""
_ANONYMOUS_FIELD_STATES = """
SELECT toString(record_id) AS rid, field_name, value_state
FROM loom.memory_record_fields
WHERE org = {org:String} AND namespace = {ns:String} AND schema_name = {schema:String}
  AND record_id IN {ids:Array(UUID)} AND tombstoned_at IS NULL
LIMIT 1 BY record_id, field_name"""


async def _heads_by_ids(
    org: str, namespace: str, record_ids: list[str], schema_name: str
) -> list[MemoryRecordRow]:
    """Under Postgres, the active records of `record_ids`: their heads, and the records of
    the schema with no key, which have none and are read from ClickHouse. An id the scan
    found active that Postgres has since superseded has no head and is left out, as the
    next scan leaves it out."""
    heads, states = await pg_records.heads_by_ids(org, namespace, record_ids)
    held = {str(h["rid"]) for h in heads}
    missing = sorted({r for r in record_ids if r not in held})
    rows: list[dict[str, Any]] = [{**h, "status": "active"} for h in heads]
    if missing and schema_name:
        params = {"org": org, "ns": namespace, "schema": schema_name, "ids": missing}
        anonymous = await get_client().query_all(_ANONYMOUS_RECORDS, params=params)
        if anonymous:
            params["ids"] = [str(r["rid"]) for r in anonymous]
            for f in await get_client().query_all(_ANONYMOUS_FIELD_STATES, params=params):
                states.setdefault(str(f["rid"]), {})[str(f["field_name"])] = str(f["value_state"])
            rows = sorted([*rows, *anonymous], key=lambda r: r["updated_at"], reverse=True)
    return [_record_out(r, states) for r in rows]


def _record_out(row: Mapping[str, Any], states: Mapping[str, dict[str, str]]) -> MemoryRecordRow:
    try:
        record = json.loads(str(row.get("record_json") or "{}"))
    except json.JSONDecodeError:
        record = {}
    rid = str(row["rid"])
    return MemoryRecordRow(
        record_id=rid,
        memory_key=str(row.get("memory_key") or ""),
        memory_id=str(row.get("mid") or ""),
        record=record,
        field_states=states.get(rid, {}),
        status=row["status"],
        valid_at=row.get("valid_at"),
        valid_to=row.get("valid_to"),
    )


async def handle_memory_record_query(
    input: MemoryRecordQueryInput,
) -> MemoryRecordQueryOutput:
    instants = resolve_instants(known_as_of=input.known_as_of, as_of=input.as_of, now=utc_now())
    if instants is not None:
        return await query_at(input, instants)
    sql, params = _build_record_query(input)
    # the caller's filters shape the statement: the caller-shaped ceilings apply
    with caller_shaped():
        rows = await get_client().query_all(sql, params=params)
    ids = [str(r["record_id"]) for r in rows[: input.limit]]
    return MemoryRecordQueryOutput(
        rows=await _records_by_ids(input.org, input.namespace, ids, schema_name=input.schema_name),
        truncated=len(rows) > input.limit,
    )


async def handle_memory_record_history(
    input: MemoryRecordHistoryInput,
) -> MemoryRecordHistoryOutput:
    return MemoryRecordHistoryOutput(
        rows=await _records_by_ids(
            input.org,
            input.namespace,
            [input.record_id],
            history=True,
        )
    )


async def handle_memory_record_conflicts(
    input: MemoryRecordConflictsInput,
) -> MemoryRecordConflictsOutput:
    where = ["org = {org:String}", "namespace = {ns:String}", "tombstoned_at IS NULL"]
    params: dict[str, Any] = {"org": input.org, "ns": input.namespace, "limit": input.limit + 1}
    if input.schema_name:
        where.append("schema_name = {schema:String}")
        params["schema"] = input.schema_name
    if input.memory_key:
        where.append("memory_key = {key:String}")
        params["key"] = input.memory_key
    if input.open_only:
        where.append("resolved_at IS NULL")
    rows = await get_client().query_all(
        f"""
        SELECT schema_name, memory_key, field_name, prior_value, incoming_value,
               toString(prior_record_id) AS prid, toString(incoming_record_id) AS irid,
               toString(prior_memory_id) AS pmid, toString(incoming_memory_id) AS imid,
               detected_at, resolved_at
        FROM loom.memory_record_conflicts FINAL
        WHERE {" AND ".join(where)}
        ORDER BY detected_at DESC, schema_name, memory_key, field_name
        LIMIT {{limit:UInt32}}
        """,
        params=params,
    )

    def _val(raw: Any) -> Any:
        try:
            return json.loads(str(raw)) if raw not in (None, "") else None
        except json.JSONDecodeError:
            return str(raw)

    out = [
        MemoryRecordConflictRow(
            schema_name=str(r["schema_name"]),
            memory_key=str(r["memory_key"]),
            field_name=str(r["field_name"]),
            prior_value=_val(r.get("prior_value")),
            incoming_value=_val(r.get("incoming_value")),
            prior_record_id=str(r["prid"]),
            incoming_record_id=str(r["irid"]),
            prior_memory_id=str(r.get("pmid") or ""),
            incoming_memory_id=str(r.get("imid") or ""),
            detected_at=r.get("detected_at"),
            resolved_at=r.get("resolved_at"),
        )
        for r in rows[: input.limit]
    ]
    return MemoryRecordConflictsOutput(rows=out, truncated=len(rows) > input.limit)


async def record_tally(org: str, namespace: str) -> tuple[int, datetime | None]:
    """How many active records the namespace holds, and the newest write."""
    return await active_record_tally(org, namespace)
