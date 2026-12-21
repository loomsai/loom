"""Under the Postgres authority, the first boot's copy of the record heads from their
ClickHouse projection, and the reconcile of the two after a restore
(`server/memory/app/records_boot.py` runs both): the projection's pages and reads, and the
Postgres statements. The heads and their write path are `pg_records`'s."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any
from uuid import UUID

from server.core import jobs, pg
from server.core.datetimes import as_aware_utc
from server.core.repo_base import _CHClient, _default_client
from server.memory.store import pg_records
from server.memory.store.pg_records import (
    _FIELD,
    _INSERT_HEAD,
    _SELECT_FIELD,
    _SELECT_HEAD,
    _field,
    _field_values,
    _head_values,
    _record,
)
from server.memory.store.rows import next_version

# ------------------------------------------------- the projection's pages and reads

# The columns a copied head holds, as loom.memory_records holds them. record_id, schema_id
# and memory_id stay UUID columns: an alias toString(record_id) AS record_id would shadow
# the column in the WHERE.
_COPIED_RECORD = (
    "record_id, org, namespace, schema_id, schema_name, memory_key, memory_id, "
    "identity_agent, user_id, session_id, record_json, status, valid_at, valid_to, version, "
    "created_at, updated_at, tombstoned_at"
)
_COPIED_FIELD = (
    "org, namespace, record_id, field_name, field_type, value_string, value_number, "
    "value_bool, value_state, evidence_id"
)
# An active keyed record's row: the newest row of an active record is active, so a read of
# such rows alone misses no head, and skips the superseded rows merges have folded.
_KEYED_ACTIVE = "status = 'active' AND tombstoned_at IS NULL AND memory_key <> ''"
_RECORD_KEY = ("org", "namespace", "schema_name", "memory_key")
_FIELD_KEY = ("org", "namespace", "schema_name", "field_name", "record_id")
# Rows per page of a copy: a page is two ClickHouse reads and one Postgres transaction.
COPY_PAGE = 5000  # not a setting: a one-time copy's page


def _bound(columns: Sequence[str], prefix: str, last: str) -> str:
    """The rows past (`>`), or up to (`<`, the last column `<=`), the key `prefix`_<column>
    in sort-key order, spelled column by column: ClickHouse's key analysis skips a tuple
    comparison."""
    op = ">" if prefix == "a" else "<"
    column, *rest = columns
    param = f"{{{prefix}_{column}:{'UUID' if column == 'record_id' else 'String'}}}"
    if not rest:
        return f"{column} {last} {param}"
    inner = _bound(rest, prefix, last)
    return f"({column} {op} {param} OR ({column} = {param} AND {inner}))"


def _key_params(columns: Sequence[str], prefix: str, key: Sequence[Any]) -> dict[str, Any]:
    return {f"{prefix}_{c}": str(v) for c, v in zip(columns, key, strict=True)}


async def _copy_page(
    table: str,
    key: Sequence[str],
    after: Sequence[Any] | None,
    limit: int,
    *,
    keyed: str,
    rows_sql: str,
    ch: _CHClient,
) -> tuple[list[dict[str, Any]], tuple[Any, ...] | None]:
    """One page of a copy's walk of `table` in its sort-key order past `after`: first the
    next `limit` keys matching `keyed`, with no FINAL so that the LIMIT stops the read, the
    last one closing the page; then `rows_sql` over the range from `after` to that key
    matching `keyed`, FINAL, which takes the whole of the last key too. The page's last
    key, None once the table has ended. Each page reads its range once, so the walk reads
    the table about twice, whatever history it holds."""
    past = f"{_bound(key, 'a', '>')} AND " if after is not None else ""
    start = _key_params(key, "a", after) if after is not None else {}
    keys = await ch.query_all(
        f"SELECT {', '.join(key)} FROM {table} WHERE {past}{keyed} "
        f"ORDER BY {', '.join(key)} LIMIT {{lim:UInt32}} SETTINGS max_threads = 1",
        params={**start, "lim": int(limit)},
    )
    if not keys:
        return [], None
    last = tuple(keys[-1][c] for c in key)
    # The leading column's range first, which the key analysis reads at once.
    orgs = "org >= {a_org:String} AND " if after is not None else ""
    rows = await ch.query_all(
        f"{rows_sql} WHERE {orgs}org <= {{z_org:String}} AND {past}{_bound(key, 'z', '<=')} "
        f"AND {keyed} ORDER BY {', '.join(key)}",
        params={**start, **_key_params(key, "z", last)},
    )
    return rows, last


async def copy_heads_page(
    after: Sequence[Any] | None, limit: int = COPY_PAGE, *, ch: _CHClient | None = None
) -> tuple[list[dict[str, Any]], tuple[Any, ...] | None]:
    """The active keyed records of the next keys past `after` (org, namespace, schema_name,
    memory_key), each head's newest version first (`pg_records.head_key`: a writer's, for a
    schema of `pg_records.PER_WRITER`), and the page's last key, None once the table has
    ended."""
    rows, last = await _copy_page(
        "loom.memory_records",
        _RECORD_KEY,
        after,
        limit,
        keyed=_KEYED_ACTIVE,
        rows_sql=f"SELECT {_COPIED_RECORD} FROM loom.memory_records FINAL",
        ch=ch or _default_client(),
    )
    rows.sort(key=lambda r: (r["org"], r["namespace"], *pg_records.head_key(r), -int(r["version"])))
    return rows, last


async def copy_fields_page(
    after: Sequence[Any] | None, limit: int = COPY_PAGE, *, ch: _CHClient | None = None
) -> tuple[list[dict[str, Any]], tuple[Any, ...] | None]:
    """The live field rows past `after` (org, namespace, schema_name, field_name,
    record_id) in that order, `limit` of them, and the page's last key, None once the table
    has ended. Read in the table's own key order, which has no memory_key: a read of a
    page's records by id would read most of each field's range."""
    rows, last = await _copy_page(
        "loom.memory_record_fields",
        _FIELD_KEY,
        after,
        limit,
        keyed="tombstoned_at IS NULL",
        rows_sql=f"SELECT {_COPIED_FIELD} FROM loom.memory_record_fields FINAL",
        ch=ch or _default_client(),
    )
    return rows, None if last is None else (*last[:-1], str(last[-1]))


async def projection_keys_since(
    after: datetime, *, ch: _CHClient | None = None
) -> list[tuple[str, str, str, str]]:
    """(org, namespace, schema_name, memory_key) of every keyed record a row was written
    for at or after `after`: a scan of the table, which `loom reconcile` runs once."""
    rows = await (ch or _default_client()).query_all(
        "SELECT DISTINCT org, namespace, schema_name, memory_key FROM loom.memory_records "
        "WHERE updated_at >= {after:DateTime} AND memory_key <> ''",
        params={"after": after},
    )
    return [(r["org"], r["namespace"], r["schema_name"], r["memory_key"]) for r in rows]


async def projection_of_keys(
    org: str, namespace: str, keys: Sequence[tuple[str, str]], *, ch: _CHClient | None = None
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """The active records the projection holds at the (schema_name, memory_key) pairs, and
    the newest version it holds of each record of the keys, by record id."""
    ch = ch or _default_client()
    params = {"org": org, "ns": namespace, "keys": [tuple(k) for k in keys]}
    scope = (
        "WHERE org = {org:String} AND namespace = {ns:String} "
        "AND (schema_name, memory_key) IN {keys:Array(Tuple(String, String))}"
    )
    active = await ch.query_all(
        f"SELECT {_COPIED_RECORD} FROM loom.memory_records FINAL {scope} AND {_KEYED_ACTIVE}",
        params=params,
    )
    newest = await ch.query_all(
        "SELECT toString(record_id) AS rid, max(version) AS newest FROM loom.memory_records "
        f"{scope} GROUP BY record_id",
        params=params,
    )
    return active, {str(r["rid"]): int(r["newest"]) for r in newest}


# ------------------------------------------------- the Postgres side

# The text of a `memory_records` row a head holds as it is: its key and identity, and its
# JSON, which a record write builds as ASCII.
_HEAD_TEXT = (
    "org",
    "namespace",
    "schema_name",
    "memory_key",
    "identity_agent",
    "user_id",
    "session_id",
    "record_json",
)
# A field row's text a head holds as it is; `value_string` is held as JSON text.
_FIELD_TEXT = ("field_name", "field_type", "value_state")

_COPY_FIELDS = (
    f"INSERT INTO loom.record_fields ({', '.join(_FIELD)}) "
    f"SELECT {', '.join(f'f.{c}' for c in _FIELD)} FROM unnest($1::text[], $2::text[], "
    "$3::uuid[], $4::text[], $5::text[], $6::text[], $7::float8[], $8::bool[], $9::text[], "
    f"$10::uuid[]) AS f({', '.join(_FIELD)}) "
    "JOIN loom.records r ON r.org = f.org AND r.namespace = f.namespace "
    "AND r.record_id = f.record_id ON CONFLICT DO NOTHING"
)


def storable_head(record: Mapping[str, Any]) -> bool:
    """Whether Postgres can hold `record`, a `memory_records` row, as a head."""
    return not pg.unstorable([record[c] for c in _HEAD_TEXT])


def storable_field(row: Mapping[str, Any]) -> bool:
    """Whether Postgres can hold `row`, a `memory_record_fields` row, as a head's field
    row: its value is held as JSON text."""
    return not pg.unstorable([row[c] for c in ("org", "namespace", *_FIELD_TEXT)])


async def copy_heads(
    conn: Any, heads: Sequence[Mapping[str, Any]], closed: Sequence[Mapping[str, Any]]
) -> int:
    """One page of the boot's copy of the active keyed records: each of `heads` inserted,
    a head Postgres already holds left as it is, and the `closed` versions of the other
    active records of their heads in ready `record.publish` jobs, one for each (org,
    namespace), since a job is an org's. The heads written."""
    if heads:
        await conn.executemany(
            _INSERT_HEAD + " ON CONFLICT DO NOTHING", [_head_values(h) for h in heads]
        )
    groups: dict[tuple[str, str], list[Mapping[str, Any]]] = {}
    for row in closed:
        groups.setdefault((row["org"], row["namespace"]), []).append(row)
    for (org, namespace), rows in sorted(groups.items()):
        payload = pg_records.encode_payload(rows)
        await jobs.enqueue(org, pg_records.KIND, payload, namespace=namespace, conn=conn)
    return len(heads)


async def copy_fields(conn: Any, rows: Sequence[Mapping[str, Any]]) -> int:
    """One page of the boot's copy of the field rows: those of a record a head holds, each
    inserted once. The rows written."""
    if not rows:
        return 0
    values = [_field_values(r) for r in rows]
    status = await conn.execute(_COPY_FIELDS, *(list(col) for col in zip(*values, strict=True)))
    return int(status.rsplit(" ", 1)[-1])


async def head_keys_since(after: datetime) -> list[tuple[str, str, str, str]]:
    """(org, namespace, schema_name, memory_key) of each key a head of was written at or
    after `after`: a scan of the table, which `loom reconcile` runs once."""
    rows = await pg.fetch(
        "SELECT DISTINCT org, namespace, schema_name, memory_key FROM loom.records "
        "WHERE updated_at >= $1",
        as_aware_utc(after),
    )
    return [(r["org"], r["namespace"], r["schema_name"], r["memory_key"]) for r in rows]


async def heads_of_keys(
    org: str, namespace: str, keys: Sequence[tuple[str, str]], *, conn: Any = None
) -> dict[tuple[str, ...], pg_records.Prior]:
    """The heads of the (schema_name, memory_key) pairs, with their field rows, by
    `pg_records.head_key`; read in `conn` when given."""
    fetch = pg.fetch if conn is None else conn.fetch
    rows = await fetch(
        f"SELECT {_SELECT_HEAD} FROM loom.records WHERE org = $1 AND namespace = $2 "
        "AND (schema_name, memory_key) IN (SELECT * FROM unnest($3::text[], $4::text[]))",
        org,
        namespace,
        [s for s, _ in keys],
        [k for _, k in keys],
    )
    fields: dict[str, list[dict[str, Any]]] = {}
    if rows:
        found = await fetch(
            f"SELECT record_id::text AS rid, {_SELECT_FIELD} FROM loom.record_fields "
            "WHERE org = $1 AND namespace = $2 AND record_id = ANY($3::uuid[]) "
            "ORDER BY field_name",
            org,
            namespace,
            [UUID(r["record_id"]) for r in rows],
        )
        for f in found:
            fields.setdefault(f["rid"], []).append(_field({k: f[k] for k in _FIELD[2:]}))
    return {
        pg_records.head_key(r): pg_records.Prior(_record(r), fields.get(r["record_id"], []))
        for r in rows
    }


async def republish(
    org: str,
    namespace: str,
    heads: Sequence[tuple[pg_records.Prior, int]],
    closed: Sequence[tuple[Mapping[str, Any], str | None]],
) -> tuple[int, int]:
    """The reconcile's repair of one namespace, in one transaction under the keys' record
    locks, its rows in a ready `record.publish` job. Each of `heads` (with the newest
    version the projection holds of it) is raised above that version and sent again,
    unless a write replaced it since. Each `closed` version is sent unless its key's head
    changed since the repair read it (it comes with that head's record id, None for none).
    Returns the heads sent and the records closed."""
    closed_keys = [_key_of(r) for r, _ in closed]
    records: list[Mapping[str, Any]] = []
    fields: list[dict[str, Any]] = []
    async with pg.transaction() as conn:
        locked = [_key_of(p.record) for p, _ in heads] + closed_keys
        await pg_records.lock_keys(conn, org, namespace, locked)
        if closed:
            now = await heads_of_keys(org, namespace, closed_keys, conn=conn)
            ids = {key: head.record["record_id"] for key, head in now.items()}
            records += [r for r, seen in closed if ids.get(pg_records.head_key(r)) == seen]
        shut = len(records)
        for prior, above in heads:
            version = max(next_version(), above + 1)
            raised = await conn.fetchval(
                "UPDATE loom.records SET version = $4 WHERE org = $1 AND namespace = $2 "
                "AND record_id = $3::uuid RETURNING 1",
                org,
                namespace,
                prior.record["record_id"],
                version,
            )
            if raised is None:
                continue  # replaced since the read: its writer's job carries it
            record = {**prior.record, "version": version}
            records.append(record)
            fields += [
                {
                    **f,
                    "org": org,
                    "namespace": namespace,
                    "schema_name": record["schema_name"],
                    "record_id": record["record_id"],
                    "version": version,
                    "created_at": record["created_at"],
                    "tombstoned_at": None,
                }
                for f in prior.fields
            ]
        if records:
            payload = pg_records.encode_payload(records, fields)
            await jobs.enqueue(org, pg_records.KIND, payload, namespace=namespace, conn=conn)
    return len(records) - shut, shut


def _key_of(record: Mapping[str, Any]) -> tuple[str, str]:
    return str(record["schema_name"]), str(record["memory_key"])
