"""Record schemas: the ClickHouse statements of loom.memory_schemas, one version row per
schema name, and loom.memory_schema_fields, one per field of a schema id. Under the Postgres
authority each function branches once at its entry to `pg_record_schemas`, whose one row
per name holds both; rows go in and come back in the ClickHouse tables' shape either way.

`copy_page` reads ClickHouse alone: the first boot under the Postgres authority copies the
rows with it (`server/memory/app/record_schemas_boot.py`)."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

from server.core import boot_copies, pg
from server.core.repo_base import _CHClient, _default_client
from server.memory.store import pg_record_schemas

# A schema's loom.memory_schemas row and the loom.memory_schema_fields rows of its id.
SchemaRows = tuple[dict[str, Any], list[dict[str, Any]]]


async def by_name(org: str, namespace: str, name: str) -> dict[str, Any] | None:
    """The name's schema unless tombstoned: its id, name, description and status. Postgres
    reads its `fields` in the same row; ClickHouse reads them in `fields`."""
    if pg.enabled():
        return await pg_record_schemas.by_name(org, namespace, name)
    return await _default_client().query_one(
        """
        SELECT toString(schema_id) AS schema_id, name, description, status
        FROM loom.memory_schemas FINAL
        WHERE org = {org:String}
          AND namespace = {ns:String}
          AND name = {name:String}
          AND tombstoned_at IS NULL
        LIMIT 1
        """,
        params={"org": org, "ns": namespace, "name": name},
    )


async def fields(org: str, namespace: str, schema: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The fields of `schema`, a row `by_name` returned, in field-name order: the ones
    Postgres read with it, or a ClickHouse read by its schema id."""
    if pg.enabled():
        return list(schema["fields"])
    return await _ch_fields(org, namespace, str(schema["schema_id"]))


async def _ch_fields(org: str, namespace: str, schema_id: str) -> list[dict[str, Any]]:
    return await _default_client().query_all(
        """
        SELECT field_name, field_type, required, identity, enum_values, constraints,
               description
        FROM loom.memory_schema_fields FINAL
        WHERE org = {org:String}
          AND namespace = {ns:String}
          AND schema_id = {schema_id:UUID}
          AND tombstoned_at IS NULL
        ORDER BY field_name
        """,
        params={"org": org, "ns": namespace, "schema_id": schema_id},
    )


async def _insert(schema: Mapping[str, Any], field_rows: Sequence[Mapping[str, Any]]) -> None:
    ch = _default_client()
    await ch.insert("loom.memory_schemas", [dict(schema)])
    await ch.insert("loom.memory_schema_fields", [dict(f) for f in field_rows])


async def register(schema: Mapping[str, Any], field_rows: Sequence[Mapping[str, Any]]) -> None:
    """Make `schema` with `field_rows` the schema of its name, replacing the one it held."""
    if pg.enabled():
        return await pg_record_schemas.register(schema, field_rows)
    await _insert(schema, field_rows)


async def propose(
    org: str, namespace: str, name: str, rows: Callable[[], SchemaRows]
) -> SchemaRows | None:
    """`register` the rows `rows()` validates and builds, unless an active schema holds
    the name: the rows written, or None. ClickHouse reads the name first, so a proposal
    over an active schema is refused before `rows()` checks its fields; Postgres decides
    in the write, so a register of the name between the two cannot be replaced."""
    if pg.enabled():
        built = rows()
        return built if await pg_record_schemas.propose(*built) else None
    existing = await by_name(org, namespace, name)
    if existing is not None and str(existing.get("status") or "") == "active":
        return None
    schema, field_rows = rows()
    await _insert(schema, field_rows)
    return schema, field_rows


async def approve(
    org: str,
    namespace: str,
    name: str,
    *,
    status: str,
    version: int,
    created_by: str,
    now: datetime,
) -> bool:
    """Set the name's schema to `status`, stamped by `created_by` at `now`: whether it
    has one. Postgres stamps it with its own clock."""
    if pg.enabled():
        return await pg_record_schemas.approve(
            org, namespace, name, status=status, version=version, created_by=created_by
        )
    row = await by_name(org, namespace, name)
    if not row:
        return False
    await _default_client().insert(
        "loom.memory_schemas",
        [
            {
                "schema_id": row["schema_id"],
                "org": org,
                "namespace": namespace,
                "name": name,
                "description": str(row.get("description") or ""),
                "status": status,
                "version": version,
                "created_at": now,
                "created_by": created_by,
                "tombstoned_at": None,
            }
        ],
    )
    return True


async def add_fields(
    org: str, namespace: str, schema: Mapping[str, Any], field_rows: Sequence[Mapping[str, Any]]
) -> int:
    """Write `field_rows` to `schema`, a row `by_name` returned: how many were written.
    ClickHouse folds two concurrent writes of one field name; Postgres appends only the
    names the schema lacks, and none once a register replaced it."""
    if pg.enabled():
        return await pg_record_schemas.add_fields(
            org, namespace, str(schema["name"]), str(schema["schema_id"]), field_rows
        )
    await _default_client().insert("loom.memory_schema_fields", [dict(f) for f in field_rows])
    return len(field_rows)


async def namespace_schemas(
    org: str, namespace: str, *, include_proposed: bool, limit: int
) -> list[dict[str, Any]]:
    """The namespace's schemas in name order, each with its `fields`: the active ones, or
    every one not tombstoned with `include_proposed`."""
    if pg.enabled():
        return await pg_record_schemas.namespace_schemas(
            org, namespace, include_proposed=include_proposed, limit=limit
        )
    status_filter = "" if include_proposed else "AND status = 'active'"
    rows = await _default_client().query_all(
        f"""
        SELECT toString(schema_id) AS schema_id, name, description, status
        FROM loom.memory_schemas FINAL
        WHERE org = {{org:String}}
          AND namespace = {{ns:String}}
          AND tombstoned_at IS NULL
          {status_filter}
        ORDER BY name
        LIMIT {{lim:UInt32}}
        """,
        params={"org": org, "ns": namespace, "lim": limit},
    )
    return [
        row | {"fields": await _ch_fields(org, namespace, str(row["schema_id"]))} for row in rows
    ]


_COPIED = (
    "toString(schema_id) AS schema_id",
    "org",
    "namespace",
    "name",
    "description",
    "status",
    "version",
    "created_at",
    "created_by",
    "tombstoned_at",
)


async def copy_page(
    after: str | None, *, ch: _CHClient | None = None
) -> tuple[list[dict[str, Any]], str | None]:
    """The newest row of each schema name of the page past the cursor `after` (None at the
    start), in key order (`boot_copies.walk`), each with the `fields` of its schema id, and
    the next page's cursor, None once the page was the table's tail. The field rows are
    read on the fields' key prefix; those of an id a name no longer holds are not read: no
    read reads them."""
    ch = ch or _default_client()
    rows, last = await boot_copies.walk(
        ch, "loom.memory_schemas", pg_record_schemas.KEY, _COPIED, after
    )
    if not rows:
        return [], last
    # schema_id stays the UUID column: an alias toString(schema_id) AS schema_id would
    # shadow it in the WHERE, and no field row would match.
    found = await ch.query_all(
        "SELECT org, namespace, schema_id, field_name, field_type, "
        "required, identity, enum_values, constraints, description "
        "FROM loom.memory_schema_fields FINAL "
        "WHERE org IN {orgs:Array(String)} AND namespace IN {namespaces:Array(String)} "
        "AND schema_id IN {ids:Array(UUID)} AND tombstoned_at IS NULL "
        "ORDER BY org, namespace, schema_id, field_name",
        params={
            "orgs": sorted({r["org"] for r in rows}),
            "namespaces": sorted({r["namespace"] for r in rows}),
            "ids": [r["schema_id"] for r in rows],
        },
    )
    by_id: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for f in found:
        by_id.setdefault((f["org"], f["namespace"], str(f["schema_id"])), []).append(f)
    out = [r | {"fields": by_id.get((r["org"], r["namespace"], r["schema_id"]), [])} for r in rows]
    return out, last
