"""The one encoding of a live result's rows: every engine's values as JSON values, each
row's text measured once, and the digest of the rows in order.

A row is kept as a tuple of JSON values (`normalise`, or an engine's own decoder by
column type), so its size (`row_text`) and its digest (`rows_sha256`) never depend on
how a reply renders it. `TableBuilder` does all of a row's work in one pass as the rows
are read: decode, project to the call's columns, measure, digest and keep, and refuses a
row past the call's row or byte bound or past what the process may hold.
"""

from __future__ import annotations

import base64
import hashlib
import json
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from enum import Enum
from ipaddress import IPv4Address, IPv6Address
from typing import Any, Final, Literal
from uuid import UUID

from server.live.domain.model import JsonValue, ResultTable

# not a setting: the largest integer a JSON reader holds exactly; a wider one is sent as
# its text.
SAFE_INT_MAX: Final = 2**53 - 1
# The rows' bytes are reserved from the process's bound this many at a time.
# not a setting: a bookkeeping step, alike on every deployment
RESERVE_CHUNK: Final = 1 << 20

Stopped = Literal["rows", "bytes", "budget"]


def normalise(value: Any) -> JsonValue:
    """`value` as the JSON value a reply carries: a time as ISO 8601 UTC with `Z` (its
    fraction only when not zero), a date as `YYYY-MM-DD`, an integer past
    ±`SAFE_INT_MAX` and every Decimal as its exact text, a non-finite number as None, a
    UUID, address or enum as its text, bytes as base64, a duration as seconds, a sequence
    as a list and a mapping as an object with text keys."""
    if value is None or isinstance(value, bool | str):
        return value
    if isinstance(value, int):
        return value if -SAFE_INT_MAX <= value <= SAFE_INT_MAX else str(value)
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Decimal):
        # Fixed point: str() writes a small one as 1E-7.
        return format(value, "f") if value.is_finite() else None
    if isinstance(value, datetime):
        at = value.astimezone(UTC) if value.tzinfo else value.replace(tzinfo=UTC)
        return at.isoformat().replace("+00:00", "Z")
    if isinstance(value, date | time):
        return value.isoformat()
    if isinstance(value, timedelta):
        return value.total_seconds()
    if isinstance(value, Enum):
        return normalise(value.value)
    if isinstance(value, UUID | IPv4Address | IPv6Address):
        return str(value)
    if isinstance(value, bytes | bytearray | memoryview):
        return base64.b64encode(bytes(value)).decode()
    if isinstance(value, Mapping):
        return {str(k): normalise(v) for k, v in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [normalise(v) for v in value]
    return str(value)


def row_text(row: Sequence[JsonValue]) -> str:
    """A row's JSON text: the measure of its size in a reply (`units.reply_chars`'s)."""
    return json.dumps(list(row))


def rows_sha256(rows: Iterable[Sequence[JsonValue]]) -> str:
    """The sha256 hex of each row's text and a newline, in order."""
    h = hashlib.sha256()
    for row in rows:
        h.update(row_text(row).encode())
        h.update(b"\n")
    return h.hexdigest()


def _normalised(raw: Sequence[Any]) -> tuple[JsonValue, ...]:
    return tuple(normalise(v) for v in raw)


class TableBuilder:
    """A leg's result, built row by row as it is read.

    `columns` are the operation's declared (name, type) pairs and `fields` the call's
    columns in its order (None: every declared one, each name a declared one). `decode`
    turns a whole row, by the positions of the columns it was read with, into JSON
    values; None normalises each value. `reserve(n)` asks the process for `n` more bytes
    of rows and answers False at its bound."""

    def __init__(
        self,
        columns: Sequence[tuple[str, str]],
        *,
        fields: Sequence[str] | None,
        max_bytes: int,
        max_rows: int | None,
        reserve: Callable[[int], bool],
        decode: Callable[[Sequence[Any]], Sequence[JsonValue]] | None = None,
    ) -> None:
        if fields is None:
            self._pick: tuple[int, ...] | None = None
            self.columns = tuple((name, kind) for name, kind in columns)
        else:
            at = {name: i for i, (name, _) in enumerate(columns)}
            self._pick = tuple(at[f] for f in fields)
            self.columns = tuple((columns[i][0], columns[i][1]) for i in self._pick)
        self._max_bytes = max_bytes
        self._max_rows = max_rows
        self._reserve = reserve
        self._decode = decode or _normalised
        self._rows: list[tuple[JsonValue, ...]] = []
        self._sizes: list[int] = []
        self._sha = hashlib.sha256()
        self._reserved = 0
        # Bytes of row text kept.
        self.bytes = 0
        # Why the last row was refused; None while rows are taken.
        self.stopped: Stopped | None = None

    @property
    def rows(self) -> int:
        """Rows kept so far."""
        return len(self._rows)

    def add(self, raw: Sequence[Any]) -> bool:
        """Keep the row `raw`: decoded whole, projected to the call's columns, measured
        and folded into the digest once. False, keeping nothing of it, for the row after
        `max_rows` (proof that more exist), a row that would pass `max_bytes`, or one
        whose bytes the process refuses (`stopped` says which)."""
        if self.stopped is not None:
            return False
        if self._max_rows is not None and len(self._rows) >= self._max_rows:
            self.stopped = "rows"
            return False
        values = self._decode(raw)
        row = tuple(values) if self._pick is None else tuple(values[i] for i in self._pick)
        text = row_text(row)
        size = len(text)
        if self.bytes + size > self._max_bytes:
            self.stopped = "bytes"
            return False
        if not self.room(size):
            return False
        self._sha.update(text.encode())
        self._sha.update(b"\n")
        self._rows.append(row)
        self._sizes.append(size)
        self.bytes += size
        return True

    def room(self, n: int) -> bool:
        """Whether `n` bytes past the rows kept fit what the process granted this table,
        asking it for more `RESERVE_CHUNK`s as they are needed; False, refusing every
        later row as `budget`, when it refuses. A reader asks it for a row it is still
        reading, whose reservation the row then uses."""
        need = self.bytes + n
        while self._reserved < need:
            if not self._reserve(RESERVE_CHUNK):
                self.stopped = "budget"
                return False
            self._reserved += RESERVE_CHUNK
        return True

    def stop(self, reason: Stopped) -> None:
        """Refuse every later row for `reason`: a read the engine stopped itself (a line
        past the byte bound)."""
        if self.stopped is None:
            self.stopped = reason

    def build(self, *, exact: bool) -> ResultTable:
        """The table of the rows kept. `exact`: the read ended with every row taken, so
        the total is the rows kept; else one refused row proves more exist."""
        return ResultTable(
            columns=self.columns,
            rows=tuple(self._rows),
            total=len(self._rows) if exact else len(self._rows) + 1,
            total_exact=exact,
            sizes=tuple(self._sizes),
            rows_sha256=self._sha.hexdigest(),
        )
