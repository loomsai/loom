"""The statements and the row codec of a record table under the Postgres authority whose
row is the record's head, changed in place at the version a writer read (`pg_reports`,
`pg_corrections`).

A record's first version is an insert that another write of the same record meets as a
primary-key conflict (`insert_new`); every later version replaces the head under the
version it was read at, so a writer that read an older head changes nothing
(`update_at_version`). The first boot copies the ClickHouse heads a page at a time in one
statement (`copy_columns`, `copy`), and marks each row it copied (`copied_at`), which
`copied` reads.

A write stores the ClickHouse table's columns, then `person_keys`, computed from the row
on every write. A read answers as ClickHouse does: the people's words decoded, times naive
UTC and arrays as lists. The words are stored as json.dumps of their text, so a NUL in them
round-trips. That text is UTF-8, ASCII-escaped only when the words hold a lone surrogate,
which UTF-8 cannot encode. Every other text a write binds is checked first: text Postgres
cannot store, or a number past a bigint column, is refused with 422 naming its column
(`refuse_unstorable`), and a read that binds such text answers as for no row, since no row
holds it.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any

from server.core import pg
from server.core.datetimes import as_aware_utc, to_naive_utc
from server.core.errors import ValidationError

BIGINT_MAX = 2**63 - 1  # not a setting: the bigint columns bound it


def millisecond(value: datetime) -> datetime:
    """`value` aware UTC, cut to the millisecond as ClickHouse's DateTime64(3) cuts it;
    timestamptz(3) would round it."""
    return as_aware_utc(value.replace(microsecond=value.microsecond // 1000 * 1000))


class HeadTable:
    """One head table: `columns` are the ClickHouse table's, in its order, `key` its
    primary key (org, namespace, the record's id), `words` the columns stored as json.dumps
    of their text, `types` the Postgres type of each column that is not text (`text[]`,
    `timestamptz`, `bigint`, `smallint` or `double precision`), and `person_keys` the keys
    of a row's names."""

    def __init__(
        self,
        table: str,
        key: tuple[str, str, str],
        columns: tuple[str, ...],
        *,
        words: frozenset[str],
        types: Mapping[str, str],
        person_keys: Callable[[Mapping[str, Any]], list[str]],
    ) -> None:
        self.columns = columns
        self.words = words
        self.types = types
        self.person_keys = person_keys
        # What a write stores: the columns, then the keys computed from them.
        self.stored = (*columns, "person_keys")
        self.arrays = frozenset(c for c, t in types.items() if t == "text[]")
        self.bigints = tuple(c for c in columns if types.get(c) == "bigint")
        at_key = " AND ".join(f"{c} = ${i + 1}" for i, c in enumerate(key))
        conflict = f"ON CONFLICT ({', '.join(key)}) DO NOTHING"
        stored = ", ".join(self.stored)
        self.latest_sql = f"SELECT {', '.join(columns)} FROM {table} WHERE {at_key}"
        self.copied_sql = f"SELECT copied_at IS NOT NULL FROM {table} WHERE {at_key}"
        self.insert_sql = (
            f"INSERT INTO {table} ({stored}) "
            f"VALUES ({', '.join(f'${i + 1}' for i in range(len(self.stored)))}) "
            f"{conflict} RETURNING version"
        )
        self.update_sql = (
            f"UPDATE {table} SET "
            + ", ".join(f"{c} = ${i + 1}" for i, c in enumerate(self.stored) if c not in key)
            + " WHERE "
            + " AND ".join(f"{c} = ${self.stored.index(c) + 1}" for c in key)
            + f" AND version = ${len(self.stored) + 1} RETURNING 1"
        )
        # The boot's copy of a page: one array a column, a text[] column's as one JSON array
        # text a row, since unnest cannot take a ragged two-dimensional array.
        self.json_arrays = self.arrays | {"person_keys"}
        self.copy_sql = (
            f"INSERT INTO {table} ({stored}, copied_at) SELECT "
            + ", ".join(
                f"ARRAY(SELECT jsonb_array_elements_text(r.{c}::jsonb))::text[]"
                if c in self.json_arrays
                else f"r.{c}"
                for c in self.stored
            )
            + ", now() FROM unnest("
            + ", ".join(
                f"${i + 1}::{'text' if c in self.json_arrays else types.get(c, 'text')}[]"
                for i, c in enumerate(self.stored)
            )
            + f") AS r({stored}) {conflict}"
        )

    def _too_large(self, row: Mapping[str, Any]) -> str | None:
        """The first bigint column of `row` past what bigint holds, or None."""
        return next((c for c in self.bigints if int(row[c]) > BIGINT_MAX), None)

    def refuse_unstorable(self, row: Mapping[str, Any]) -> None:
        """ValidationError (422), before any statement, naming the first column of `row`
        that holds text Postgres cannot store or a number past bigint. The words are stored
        as JSON, which holds any text."""
        pg.refuse_unstorable({c: row[c] for c in self.columns if c not in self.words})
        if (column := self._too_large(row)) is not None:
            raise ValidationError(
                f"{column} is larger than Postgres stores ({BIGINT_MAX})", field=column
            )

    def copyable(self, row: Mapping[str, Any]) -> bool:
        """Whether the boot can copy `row`, a ClickHouse version: no text Postgres cannot
        store outside the words, and no number past bigint."""
        return not any(pg.unstorable(row[c]) for c in self.columns if c not in self.words) and (
            self._too_large(row) is None
        )

    def values(self, row: Mapping[str, Any]) -> list[Any]:
        """What a write binds for `row`, in `stored`'s order."""
        out: list[Any] = []
        for c in self.columns:
            val, kind = row[c], self.types.get(c)
            if c in self.words:
                text = str(val)
                # json.dumps escapes a NUL; only a lone surrogate needs the ASCII form.
                val = json.dumps(text, ensure_ascii=False)
                if pg.unstorable(val):
                    val = json.dumps(text)
            elif kind == "timestamptz":
                val = millisecond(val)
            elif kind == "text[]":
                val = [str(v) for v in val]
            elif kind in ("bigint", "smallint"):
                val = int(val)
            elif kind == "double precision":
                val = float(val)
            out.append(val)
        out.append(self.person_keys(row))
        return out

    def out(self, record: Any) -> dict[str, Any]:
        """A row read back as the ClickHouse read answers it, whichever of the columns it
        holds: the words decoded, times naive UTC, arrays as lists."""
        row = dict(record)
        for c, val in row.items():
            if c in self.words:
                row[c] = json.loads(val)
            elif isinstance(val, datetime):
                row[c] = to_naive_utc(val)
            elif c in self.arrays:
                row[c] = list(val)
        return row

    async def insert_new(self, conn: Any, row: Mapping[str, Any]) -> int | None:
        """`row` as its record's first head; None, writing nothing, when the record has
        one."""
        version = await conn.fetchval(self.insert_sql, *self.values(row))
        return None if version is None else int(version)

    async def update_at_version(self, conn: Any, row: Mapping[str, Any], read_version: int) -> bool:
        """`row` over its record's head while the head is still at `read_version`; False,
        writing nothing, once another write changed it or the record is gone."""
        version = int(read_version)
        return await conn.fetchval(self.update_sql, *self.values(row), version) is not None

    async def latest(self, org: str, namespace: str, record_id: str) -> dict[str, Any] | None:
        """The record's head, or None when it does not exist."""
        key = (org, namespace, record_id)
        if pg.unstorable(key):
            return None
        row = await pg.fetchrow(self.latest_sql, *key)
        return None if row is None else self.out(row)

    async def copied(self, org: str, namespace: str, record_id: str) -> bool:
        """Whether the record's head is one the boot copied from ClickHouse, whose versions
        are still there."""
        key = (org, namespace, record_id)
        return not pg.unstorable(key) and bool(await pg.fetchval(self.copied_sql, *key))

    def copy_columns(self, rows: Sequence[Mapping[str, Any]]) -> list[list[Any]]:
        """What the boot's copy binds for a page of ClickHouse heads, each `copyable`: one
        array a stored column. Built with the page's read, so it runs while the page before
        commits."""
        columns: list[list[Any]] = [[] for _ in self.stored]
        for row in rows:
            for i, (c, val) in enumerate(zip(self.stored, self.values(row), strict=True)):
                columns[i].append(json.dumps(val) if c in self.json_arrays else val)
        return columns

    async def copy(self, conn: Any, columns: list[list[Any]]) -> int:
        """The boot's copy of a page (`copy_columns`) in one statement; a record that
        already has a head keeps it. The rows inserted."""
        if not columns[0]:
            return 0
        status = await conn.execute(self.copy_sql, *columns)
        return int(status.split()[-1])
