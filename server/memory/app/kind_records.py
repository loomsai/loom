"""The writes shared by the record ops of the kinds of development knowledge (requirement,
hypothesis, experiment and decision): the fleet gate on reserved tags, each kind's
built-in record schema, and the live rows of a key's record writers.

A reserved tag (`record_kinds.RESERVED`) is written only once every live replica runs
`KINDS_MIGRATION`: an older build replaces a row's whole tag list on its next write, so it
would drop the kind status and set-aside tags it does not know.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from server.core.ch import get_client
from server.core.errors import OverloadedError
from server.core.ttl_cache import TtlCache
from server.identity.app.request_scope import request_scope
from server.identity.domain.read_scope import row_in_read_scope
from server.memory.api.models_records import MemorySchemaRegisterInput, SchemaFieldInput
from server.memory.domain.record_kinds import KINDS_MIGRATION, SCHEMA_FIELDS, KindSpec
from server.memory.store import MemoryRow, memory_rows_by_identity_keys


async def kinds_open() -> bool:
    """Every live replica runs KINDS_MIGRATION: no build that drops reserved tags serves.
    An unread fleet reads closed."""
    from server.auth.machines import fleet_at

    return await fleet_at(get_client(), KINDS_MIGRATION)


async def require_kinds_open() -> None:
    """Refuse a write of reserved tags while the fleet is not open. Every caller checks
    before it writes anything, so the refusal is resendable on an op that is not
    idempotent too (`retryable`)."""
    if not await kinds_open():
        raise OverloadedError(
            "not every replica keeps the state of requirements, hypotheses, experiments and "
            "decisions yet; retry after the rollout",
            retry_after_s=30,
            retryable=True,
        )


# The active built-in kind schemas that hold every optional field of their kind, after any
# missing ones were added, by (org, namespace, schema_id): their fields are not read again
# for ten minutes. An operator's `process_cache_entries` caps it by this name.
_COMPLETE: TtlCache[tuple[str, str, str], bool] = TtlCache(
    600.0, name="memory.decision_schema_fields", maxsize=10_000
)


async def ensure_kind_schema(org: str, namespace: str, spec: KindSpec) -> None:
    """Register the built-in schema of `spec`'s kind the first time a namespace records
    one, or add to its active schema the optional fields it lacks (a build that predates
    them registered it). Never by registering the schema again: a re-registration mints a
    new schema_id that replaces the old one, and until its field rows land a record write
    reads a schema with no fields. A caller that writes a record next reads under
    `own_write_reads()`, so the record write's schema read sees the rows this call
    inserted."""
    from server.memory.app.records import (
        _schema_by_name,
        _schema_fields,
        add_schema_fields,
        handle_memory_schema_register,
    )

    fields = SCHEMA_FIELDS[spec.kind]
    existing = await _schema_by_name(org, namespace, spec.schema)
    if existing and str(existing.get("status")) == "active":
        sid = str(existing["schema_id"])
        if _COMPLETE.get((org, namespace, sid)):
            return
        stored = {str(f["field_name"]) for f in await _schema_fields(org, namespace, sid)}
        # Optional fields only: a schema that lacks a required one was registered by hand
        # under the name, and the record write refuses its records as it always has.
        missing = [
            SchemaFieldInput(**f)
            for f in fields
            if f["name"] not in stored and not (f.get("required") or f.get("identity"))
        ]
        if missing:
            await add_schema_fields(org, namespace, sid, missing)
        _COMPLETE.put((org, namespace, sid), True)
        return
    registered = await handle_memory_schema_register(
        MemorySchemaRegisterInput(
            org=org,
            namespace=namespace,
            name=spec.schema,
            description=f"Built-in: a {spec.kind} as a first-class record.",
            fields=[SchemaFieldInput(**f) for f in fields],
            created_by=f"loom:{spec.kind}",
            status="active",
        )
    )
    _COMPLETE.put((org, namespace, registered.schema_id), True)


async def writer_heads(
    org: str, namespace: str, recs: Mapping[str, Mapping[str, Any]]
) -> dict[str, MemoryRow]:
    """The live row of each record's writer (`rec["_identity"]`), by memory key, in one
    read. A record whose writer's row is gone, or lies outside the read scope, is absent:
    that row is never read, since its id would tell of it."""
    idents = {key: (org, namespace, *rec["_identity"], key) for key, rec in recs.items()}
    scope = request_scope()
    found = await memory_rows_by_identity_keys(
        [i for i in idents.values() if row_in_read_scope(scope, i[3], i[4])]
    )
    return {key: found[i] for key, i in idents.items() if i in found}
