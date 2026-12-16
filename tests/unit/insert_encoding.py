"""What an insert does to its rows before a byte is sent, with no server: the
deduplication token `CHClient.insert` draws, then the driver's own writer over the
table's column types."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from clickhouse_connect.datatypes.registry import get_from_name
from clickhouse_connect.driver.insert import InsertContext
from clickhouse_connect.driver.transform import NativeTransform

from server.core.ch_writes import insert_dedup_token
from tests.unit.schema_ddl import columns

# A column's type ends where its first modifier starts.
_MODIFIER = re.compile(r" (?:DEFAULT|MATERIALIZED|ALIAS|CODEC)\b")


def _write(table: str, names: list[str], declared: dict[str, str], data: list[list[Any]]) -> None:
    types = [get_from_name(_MODIFIER.split(declared[name], maxsplit=1)[0]) for name in names]
    context = InsertContext(table=table, column_names=names, column_types=types, data=data)
    for _ in NativeTransform().build_insert(context):
        pass
    if context.insert_exception is not None:
        raise context.insert_exception


def encode_insert(table: str, rows: list[dict[str, Any]]) -> None:
    """Raise what `CHClient.insert` raises on `rows` of `table` before it sends them."""
    names = list(rows[0])
    insert_dedup_token(table, names, rows, "nonce")
    declared = columns(table.removeprefix("loom."))
    _write(table, names, declared, [[row.get(name) for name in names] for row in rows])


class EncodingClient:
    """A client whose `insert` encodes its rows as `CHClient.insert` does and keeps them."""

    def __init__(self) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []

    async def insert(
        self, table: str, rows: list[dict[str, Any]], settings: Any = None, **_: Any
    ) -> None:
        encode_insert(table, rows)
        self.inserts.append((table, rows))


_OTEL_DDL = Path(__file__).resolve().parents[2] / "schemas" / "otel" / "clickstack_otel_tables.sql"


def otel_columns(table: str) -> dict[str, str]:
    """`{column: type}` of `default.<table>` in `schemas/otel/clickstack_otel_tables.sql`; a
    Nested column is its `Parent.child` arrays, as an insert names them."""
    text = _OTEL_DDL.read_text()
    start = text.index(f"CREATE TABLE IF NOT EXISTS default.{table} (")
    out: dict[str, str] = {}
    parent = ""
    for line in text[start : text.index("\n)\nENGINE", start)].splitlines()[1:]:
        name, _, kind = line.strip().rstrip(",").partition(" ")
        kind = _MODIFIER.split(kind.strip(), maxsplit=1)[0]
        if name == "INDEX":
            continue
        if name == ")":
            parent = ""
        elif kind == "Nested(":
            parent = name
        elif parent:
            out[f"{parent}.{name}"] = f"Array({kind})"
        else:
            out[name.strip("`")] = kind
    return out


def encode_otel_insert(table: str, column_names: list[str], data: list[list[Any]]) -> None:
    """Raise what the driver raises on an exporter's insert: no token, its writer over the
    table's column types."""
    _write(table, column_names, otel_columns(table.rsplit(".", 1)[-1]), data)


class OtelEncodingClient:
    """The exporters' client: `insert` encodes its rows as the driver does and keeps them."""

    def __init__(self) -> None:
        self.inserts: list[tuple[str, list[dict[str, Any]]]] = []

    def insert(self, table: str, *, data: list[list[Any]], column_names: list[str]) -> None:
        encode_otel_insert(table, column_names, data)
        rows = [dict(zip(column_names, row, strict=True)) for row in data]
        self.inserts.append((table.rsplit(".", 1)[-1], rows))

    def close(self) -> None:
        pass
