"""The record schemas under the Postgres authority: loom.record_schemas, one row per schema
name holding its current schema id and that schema's fields as one JSON text list
(schemas/pg_migrations/110_record_schemas.sql). `server/memory/store/record_schemas.py`
branches here; its callers hand in and get back rows in the shape of the ClickHouse
tables loom.memory_schemas and loom.memory_schema_fields.

A register replaces the name's row with a new schema id, as the ClickHouse version row
replaces it. A read by name returns the schema with its fields, so a record write never
pairs one schema's id with another's fields. A proposal is one upsert that changes nothing
while an active schema holds the name, so a register and a proposal of one name cannot both
win. An added field is appended under the row's lock, so two concurrent additions keep
both. Times are the Postgres clock's; a copied row keeps its ClickHouse times.

`description`, `created_by` and `fields` hold JSON text (json.dumps), so any string the
ClickHouse authority stores round-trips byte for byte. A key (org, namespace, name) holding
text Postgres cannot store is refused 422 before a write, and a read binding one answers
as for no row, since no row holds it.
"""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence
from typing import Any

from server.core import pg
from server.core.datetimes import as_aware_utc

KEY = ("org", "namespace", "name")
# The columns of loom.memory_schema_fields a schema's field list keeps for each field.
FIELD_COLUMNS = (
    "field_name",
    "field_type",
    "required",
    "identity",
    "enum_values",
    "constraints",
    "description",
)
# What a write binds, in order; a register and a proposal leave `created_at` and
# `tombstoned_at` to their defaults (now, NULL), and the copy binds both.
_WRITTEN = (*KEY, "schema_id", "description", "status", "version", "created_by", "fields")
_COPIED = (*_WRITTEN, "created_at", "tombstoned_at")
_PLACES = ", ".join(f"${i}" for i in range(1, len(_WRITTEN) + 1))
# A register's update writes every column but the key, `created_at` and `tombstoned_at`
# from their defaults.
_REGISTER = (
    f"INSERT INTO loom.record_schemas AS s ({', '.join(_WRITTEN)}) VALUES ({_PLACES}) "
    "ON CONFLICT (org, namespace, name) DO UPDATE SET "
    + ", ".join(f"{c} = EXCLUDED.{c}" for c in _COPIED if c not in KEY)
)
# A proposal never replaces a live active schema: an upsert whose update matches nothing
# returns no row.
_PROPOSE = _REGISTER + " WHERE s.status <> 'active' OR s.tombstoned_at IS NOT NULL RETURNING 1"
_COPY = (
    f"INSERT INTO loom.record_schemas ({', '.join(_COPIED)}) SELECT * FROM unnest("
    "$1::text[], $2::text[], $3::text[], $4::uuid[], $5::text[], $6::text[], $7::bigint[], "
    "$8::text[], $9::text[], $10::timestamptz[], $11::timestamptz[]) "
    "ON CONFLICT (org, namespace, name) DO NOTHING RETURNING 1"
)
_APPROVE = (
    "UPDATE loom.record_schemas SET status = $4, version = $5, created_at = now(), created_by = $6 "
    "WHERE org = $1 AND namespace = $2 AND name = $3 AND tombstoned_at IS NULL RETURNING 1"
)
_SCHEMA = "schema_id::text AS schema_id, name, description, status, fields"
_BY_NAME = (
    f"SELECT {_SCHEMA} FROM loom.record_schemas "
    "WHERE org = $1 AND namespace = $2 AND name = $3 AND tombstoned_at IS NULL"
)
# The name's row while it holds the schema id the caller read: none once a register
# replaced it.
_LOCK_FIELDS = (
    "SELECT fields FROM loom.record_schemas "
    "WHERE org = $1 AND namespace = $2 AND name = $3 AND schema_id = $4 FOR UPDATE"
)
_SET_FIELDS = (
    "UPDATE loom.record_schemas SET fields = $4 WHERE org = $1 AND namespace = $2 AND name = $3"
)
_LIST = (
    f"SELECT {_SCHEMA} FROM loom.record_schemas "
    "WHERE org = $1 AND namespace = $2 AND tombstoned_at IS NULL{active} ORDER BY name LIMIT $3"
)
# The rows of the live schemas, as the instance export counts them.
LIVE = "status <> 'tombstoned' AND tombstoned_at IS NULL"


def storable(row: Mapping[str, Any]) -> bool:
    """Whether Postgres can store the key of `row`, a loom.memory_schemas row; its other
    text is stored as JSON text, which holds any string."""
    return not pg.unstorable([row[c] for c in KEY])


def _refuse_unstorable(row: Mapping[str, Any]) -> None:
    pg.refuse_unstorable({c: row[c] for c in KEY})


def _fields_text(fields: Sequence[Mapping[str, Any]]) -> str:
    """A schema's field list as stored: each field's columns, in field-name order."""
    kept = [{c: f[c] for c in FIELD_COLUMNS} for f in fields]
    return json.dumps(sorted(kept, key=lambda f: f["field_name"]))


def _values(
    schema: Mapping[str, Any], fields: Sequence[Mapping[str, Any]], columns: Sequence[str]
) -> tuple[Any, ...]:
    """What `columns` bind for `schema`, a loom.memory_schemas row, and `fields`, the
    loom.memory_schema_fields rows of its schema id."""
    out: dict[str, Any] = {
        **{c: schema[c] for c in (*KEY, "schema_id", "status", "version")},
        "description": json.dumps(schema["description"]),
        "created_by": json.dumps(schema["created_by"]),
        "fields": _fields_text(fields),
    }
    if "created_at" in columns:
        out["created_at"] = as_aware_utc(schema["created_at"])
        out["tombstoned_at"] = as_aware_utc(schema["tombstoned_at"])
    return tuple(out[c] for c in columns)


def _schema(row: Any) -> dict[str, Any]:
    """A row as the ClickHouse read of a schema by name answers it, with its `fields`."""
    return {
        "schema_id": row["schema_id"],
        "name": row["name"],
        "description": json.loads(row["description"]),
        "status": row["status"],
        "fields": list(json.loads(row["fields"])),
    }


async def by_name(org: str, namespace: str, name: str) -> dict[str, Any] | None:
    """The name's schema unless tombstoned: its id, name, description, status and
    `fields`, in field-name order, from one row."""
    if pg.unstorable([org, namespace, name]):
        return None
    row = await pg.fetchrow(_BY_NAME, org, namespace, name)
    return None if row is None else _schema(row)


async def register(schema: Mapping[str, Any], fields: Sequence[Mapping[str, Any]]) -> None:
    """Make `schema` with `fields` the schema of its name."""
    _refuse_unstorable(schema)
    await pg.execute(_REGISTER, *_values(schema, fields, _WRITTEN))


async def propose(schema: Mapping[str, Any], fields: Sequence[Mapping[str, Any]]) -> bool:
    """`register`, unless an active schema holds the name: whether it wrote."""
    _refuse_unstorable(schema)
    return await pg.fetchval(_PROPOSE, *_values(schema, fields, _WRITTEN)) is not None


async def approve(
    org: str, namespace: str, name: str, *, status: str, version: int, created_by: str
) -> bool:
    """Set the name's schema to `status`, stamped by `created_by`: whether it has one."""
    _refuse_unstorable({"org": org, "namespace": namespace, "name": name})
    found = await pg.fetchval(
        _APPROVE, org, namespace, name, status, version, json.dumps(created_by)
    )
    return found is not None


async def add_fields(
    org: str, namespace: str, name: str, schema_id: str, added: Sequence[Mapping[str, Any]]
) -> int:
    """Append to the name's schema each field of `added` it lacks, under the row's lock, so
    a concurrent addition is kept: how many were appended, 0 once a register replaced the
    schema `schema_id`."""
    if pg.unstorable([org, namespace, name]):
        return 0
    async with pg.transaction() as conn:
        stored = await conn.fetchval(_LOCK_FIELDS, org, namespace, name, schema_id)
        if stored is None:
            return 0
        have = list(json.loads(stored))
        names = {f["field_name"] for f in have}
        new = [f for f in added if f["field_name"] not in names]
        if new:
            await conn.execute(_SET_FIELDS, org, namespace, name, _fields_text(have + new))
        return len(new)


async def namespace_schemas(
    org: str, namespace: str, *, include_proposed: bool, limit: int
) -> list[dict[str, Any]]:
    """The namespace's schemas in name order, each with its `fields`, in one read: the
    active ones, or every one not tombstoned with `include_proposed`."""
    if pg.unstorable([org, namespace]):
        return []
    active = "" if include_proposed else " AND status = 'active'"
    rows = await pg.fetch(_LIST.format(active=active), org, namespace, limit)
    return [_schema(r) for r in rows]


async def copy(conn: Any, rows: Sequence[Mapping[str, Any]]) -> int:
    """The boot's copy of one page: each loom.memory_schemas row of `rows` with its
    `fields`, a name Postgres already holds left as it is. The rows inserted."""
    if not rows:
        return 0
    columns = [list(c) for c in zip(*(_values(r, r["fields"], _COPIED) for r in rows), strict=True)]
    return len(await conn.fetch(_COPY, *columns))
