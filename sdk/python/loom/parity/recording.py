"""Read a parity recording (JSONL, one recorded query a line) and its id map (CSV, each
baseline document's Loom address).

A refusal names the file, the line and the field, with a length or a code: never query or
document text, which may be private.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Protocol, TypeVar

from loom.parity.thresholds import CLASSES

RECORDING_MAX_QUERIES: Final = 100_000
LINE_MAX_BYTES: Final = 1 << 20
MAP_MAX_ROWS: Final = 2_000_000
QUERY_MAX_CHARS: Final = 8_000
NAMESPACES_MAX: Final = 16
IDENTIFIERS_MAX: Final = 16
IDENTIFIER_MAX_CHARS: Final = 200
RANKED_MAX: Final = 1_000
BASELINE_ID_MAX_CHARS: Final = 512
LINK_MAX_CHARS: Final = 2_048
ADDRESS_MAX_CHARS: Final = 2_048
NAMESPACE_MAX_CHARS: Final = 256
# Labels the token mapping keeps for itself: the default token and the reference token.
DEFAULT_LABEL: Final = "default"
REFERENCE_LABEL: Final = "reference"
RESERVED_LABELS: Final = frozenset({DEFAULT_LABEL, REFERENCE_LABEL})
# A principal's token label, in a recording and on the command line.
LABEL: Final = re.compile(r"[A-Za-z0-9._-]{1,64}")
MAP_STATES: Final = (
    "mapped",
    "deleted_upstream",
    "excluded",
    "pending_notice",
    "out_of_scope",
    "filtered",
)
# Map states that say why Loom holds no copy a reader may see.
GOVERNED: Final = ("excluded", "pending_notice", "out_of_scope", "filtered")
MAP_HEADER: Final = ("baseline_id", "address", "namespace", "state", "reason")

_QUERY_ID = re.compile(r"[A-Za-z0-9._:-]{1,128}")
_CODE = re.compile(r"[A-Za-z0-9._:-]{0,64}")
T = TypeVar("T")


class _Digest(Protocol):
    def update(self, data: bytes | memoryview, /) -> None: ...


class RecordingError(ValueError):
    """A recording or id map this replay cannot read, named by file and line."""

    def __init__(self, path: Path, line: int, why: str) -> None:
        super().__init__(f"{path.name}:{line}: {why}" if line else f"{path.name}: {why}")
        self.path, self.line, self.why = path, line, why


@dataclass(frozen=True, slots=True)
class BaselineHit:
    id: str
    link: str
    # False: deleted upstream since the recording; None: not known.
    exists: bool | None


@dataclass(frozen=True, slots=True)
class RecordedQuery:
    query_id: str
    cls: str
    query: str
    # One entry when the line gave `namespace`.
    namespaces: tuple[str, ...]
    # '' when the line names no principal.
    principal: str
    recorded_at: datetime
    filters: Mapping[str, Any]
    identifiers: tuple[str, ...]
    ranked: tuple[BaselineHit, ...]
    waived: frozenset[str]


@dataclass(frozen=True, slots=True)
class Recording:
    queries: tuple[RecordedQuery, ...]
    # The sha256 of the file's bytes.
    sha256: str


@dataclass(frozen=True, slots=True)
class MapEntry:
    address: str
    # '' to look the address up in the query's namespaces, in order.
    namespace: str
    state: str
    # A code: the report counts each document not present by its state and this.
    reason: str


@dataclass(frozen=True, slots=True)
class IdMap:
    entries: Mapping[str, MapEntry]
    sha256: str


class _Line:
    """The fields of one recording line, each read with its limit; a refusal names the line."""

    def __init__(self, path: Path, n: int, obj: dict[str, Any]) -> None:
        self.path, self.n, self.obj = path, n, obj

    def refuse(self, why: str) -> RecordingError:
        return RecordingError(self.path, self.n, why)

    def text(self, name: str, low: int, high: int, *, default: str | None = None) -> str:
        value = self.obj.get(name, default)
        if not isinstance(value, str):
            raise self.refuse(f"{name} is missing or not a string")
        if not low <= len(value) <= high:
            raise self.refuse(f"{name} has {len(value)} characters; it takes {low} to {high}")
        return value

    def texts(self, name: str, most: int, low: int, high: int) -> tuple[str, ...]:
        value = self.obj.get(name, [])
        if not isinstance(value, list) or len(value) > most:
            raise self.refuse(f"{name} must be a list of at most {most} strings")
        for item in value:
            if not isinstance(item, str) or not low <= len(item) <= high:
                raise self.refuse(f"each of {name} takes {low} to {high} characters")
        return tuple(value)

    def code(self, name: str, pattern: re.Pattern[str], *, default: str | None = None) -> str:
        value = self.obj.get(name, default)
        if not isinstance(value, str) or not pattern.fullmatch(value):
            raise self.refuse(f"{name} is missing or malformed")
        return value


class _Hashing(io.RawIOBase):
    """An unbuffered file that puts every byte read through it into `digest`, so a parser
    that reads to the end hashes the bytes it parsed, in one pass."""

    def __init__(self, f: io.RawIOBase, digest: _Digest) -> None:
        self._f, self._digest = f, digest

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        n = self._f.readinto(buffer) or 0
        self._digest.update(memoryview(buffer)[:n])
        return n


def aware_time(value: object) -> datetime | None:
    """`value` in UTC when it is an ISO 8601 time with an offset, else None."""
    try:
        at = datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
    return at.astimezone(UTC) if at is not None and at.utcoffset() is not None else None


def _opened(path: Path, read: Callable[[Path], T]) -> T:
    """`read(path)`, with a file that cannot be read refused by name."""
    try:
        return read(path)
    except OSError as e:
        raise RecordingError(path, 0, f"cannot be read ({e.strerror or type(e).__name__})") from e


def _lines(path: Path, digest: _Digest) -> Iterator[tuple[int, dict[str, Any]]]:
    """(line number, object) of each line that is not blank, each at most LINE_MAX_BYTES;
    every byte read goes into `digest`."""
    with path.open("rb") as f:
        n = 0
        while raw := f.readline(LINE_MAX_BYTES + 1):
            n += 1
            digest.update(raw)
            if len(raw) > LINE_MAX_BYTES and not raw.endswith(b"\n"):
                raise RecordingError(path, n, f"the line is over {LINE_MAX_BYTES} bytes")
            if not raw.strip():
                continue
            try:
                obj = json.loads(raw.decode("utf-8"))
            except UnicodeDecodeError as e:
                raise RecordingError(path, n, "the line is not UTF-8") from e
            except (ValueError, RecursionError) as e:
                raise RecordingError(path, n, "the line is not JSON") from e
            if not isinstance(obj, dict):
                raise RecordingError(path, n, "the line is not a JSON object")
            yield n, obj


def _namespaces(line: _Line) -> tuple[str, ...]:
    one, many = line.obj.get("namespace"), line.obj.get("namespaces")
    if (one is None) == (many is None):
        raise line.refuse("give exactly one of namespace and namespaces")
    if one is not None:
        return (line.text("namespace", 1, NAMESPACE_MAX_CHARS),)
    names = line.texts("namespaces", NAMESPACES_MAX, 1, NAMESPACE_MAX_CHARS)
    if not names or len(set(names)) != len(names):
        raise line.refuse(f"namespaces must be 1 to {NAMESPACES_MAX} distinct names")
    return names


def _recorded_at(line: _Line) -> datetime:
    if (at := aware_time(line.obj.get("recorded_at"))) is None:
        raise line.refuse("recorded_at must be an ISO 8601 time with an offset")
    return at


def _ranked(line: _Line) -> tuple[BaselineHit, ...]:
    value = line.obj.get("ranked", [])
    if not isinstance(value, list) or len(value) > RANKED_MAX:
        raise line.refuse(f"ranked must be a list of at most {RANKED_MAX} objects")
    hits: list[BaselineHit] = []
    for i, item in enumerate(value, 1):
        if not isinstance(item, dict):
            raise line.refuse(f"ranked entry {i} is not an object")
        entry = _Line(line.path, line.n, item)
        try:
            hit_id = entry.text("id", 1, BASELINE_ID_MAX_CHARS)
            link = entry.text("link", 0, LINK_MAX_CHARS, default="")
        except RecordingError as e:
            raise line.refuse(f"ranked entry {i}: {e.why}") from e
        exists = item.get("exists")
        if exists is not None and not isinstance(exists, bool):
            raise line.refuse(f"ranked entry {i}: exists must be true, false or null")
        hits.append(BaselineHit(hit_id, link, exists))
    if len({h.id for h in hits}) != len(hits):
        raise line.refuse("ranked names a baseline id twice")
    return tuple(hits)


def _query(path: Path, n: int, obj: dict[str, Any], seen: dict[str, int]) -> RecordedQuery:
    line = _Line(path, n, obj)
    kind = obj.get("kind", "query")
    if kind != "query":
        named = f" '{kind}'" if isinstance(kind, str) and _CODE.fullmatch(kind) else ""
        raise line.refuse(f"kind{named} is not one this replay reads")
    query_id = line.code("query_id", _QUERY_ID)
    if query_id in seen:
        raise line.refuse(f"query_id '{query_id}' is also on line {seen[query_id]}")
    cls = obj.get("class")
    if cls not in CLASSES:
        named = f" '{cls}'" if isinstance(cls, str) and _CODE.fullmatch(cls) else ""
        raise line.refuse(f"class{named} is not one of {', '.join(CLASSES)}")
    principal = "" if obj.get("principal", "") == "" else line.code("principal", LABEL)
    if principal in RESERVED_LABELS:
        raise line.refuse(f"principal '{principal}' is a label the token mapping keeps")
    filters = obj.get("filters", {})
    if not isinstance(filters, dict):
        raise line.refuse("filters must be an object")
    query = RecordedQuery(
        query_id=query_id,
        cls=cls,
        query=line.text("query", 1, QUERY_MAX_CHARS),
        namespaces=_namespaces(line),
        principal=principal,
        recorded_at=_recorded_at(line),
        filters=filters,
        identifiers=line.texts("identifiers", IDENTIFIERS_MAX, 1, IDENTIFIER_MAX_CHARS),
        ranked=_ranked(line),
        waived=frozenset(line.texts("waived", RANKED_MAX, 1, BASELINE_ID_MAX_CHARS)),
    )
    seen[query_id] = n
    return query


def read_recording(path: Path) -> Recording:
    """The recording's queries in file order and the sha256 of its bytes. Unknown keys are
    ignored, so a newer recorder's file reads here; `RecordingError` names the line of
    anything else this replay cannot use."""

    def read(p: Path) -> Recording:
        digest = hashlib.sha256()
        seen: dict[str, int] = {}
        queries: list[RecordedQuery] = []
        for n, obj in _lines(p, digest):
            if len(queries) == RECORDING_MAX_QUERIES:
                raise RecordingError(p, n, f"a recording holds at most {RECORDING_MAX_QUERIES}")
            queries.append(_query(p, n, obj, seen))
        return Recording(tuple(queries), digest.hexdigest())

    return _opened(path, read)


def _map_entry(path: Path, n: int, row: list[str]) -> tuple[str, MapEntry]:
    if len(row) != len(MAP_HEADER):
        raise RecordingError(path, n, f"the row has {len(row)} fields; the map has 5")
    baseline_id, address, namespace, state, reason = row
    if not 1 <= len(baseline_id) <= BASELINE_ID_MAX_CHARS:
        raise RecordingError(path, n, f"baseline_id takes 1 to {BASELINE_ID_MAX_CHARS} characters")
    if len(address) > ADDRESS_MAX_CHARS or len(namespace) > NAMESPACE_MAX_CHARS:
        raise RecordingError(path, n, "address or namespace is too long")
    state = state or "mapped"
    if state not in MAP_STATES:
        named = f" '{state}'" if _CODE.fullmatch(state) else ""
        raise RecordingError(path, n, f"state{named} is not one of {', '.join(MAP_STATES)}")
    if state == "mapped" and not address:
        raise RecordingError(path, n, "a mapped row needs an address")
    if not _CODE.fullmatch(reason):
        raise RecordingError(path, n, "reason must be a code of at most 64 characters")
    return baseline_id, MapEntry(address, namespace, state, reason)


def read_id_map(path: Path) -> IdMap:
    """The map `baseline_id,address,namespace,state,reason` by baseline id, and the sha256
    of its bytes. An empty state reads as `mapped`; `RecordingError` names the row of a
    repeated id, an unknown state, or a mapped row with no address."""

    def read(p: Path) -> IdMap:
        digest = hashlib.sha256()
        entries: dict[str, MapEntry] = {}
        with (
            p.open("rb", buffering=0) as raw,
            io.TextIOWrapper(
                io.BufferedReader(_Hashing(raw, digest)), encoding="utf-8-sig", newline=""
            ) as f,
        ):
            rows = csv.reader(f, strict=True)
            try:
                if tuple(next(rows, ())) != MAP_HEADER:
                    raise RecordingError(p, 1, f"the header must be {','.join(MAP_HEADER)}")
                for row in rows:
                    n = rows.line_num
                    if not row:
                        continue
                    if len(entries) == MAP_MAX_ROWS:
                        raise RecordingError(p, n, f"a map holds at most {MAP_MAX_ROWS} rows")
                    baseline_id, entry = _map_entry(p, n, row)
                    if baseline_id in entries:
                        raise RecordingError(p, n, "baseline_id is on an earlier row too")
                    entries[baseline_id] = entry
            except (csv.Error, UnicodeDecodeError) as e:
                raise RecordingError(p, rows.line_num, "the row is not CSV in UTF-8") from e
        return IdMap(entries, digest.hexdigest())

    return _opened(path, read)
