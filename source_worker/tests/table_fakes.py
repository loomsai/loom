"""A scripted ClickHouse for the tests of the table reader. It is the reader's transport
and its resolver, so no test sends a request: it answers the reader's statements from
the rows it holds, by the parameters each request carries."""

from __future__ import annotations

import ipaddress
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
from loom_source_worker.readers.table import TableSource
from loom_source_worker.service_backend import Profile, parse_profile
from loom_source_worker.sync_binding import SyncBinding
from loom_source_worker.sync_types import SourceReader

ORIGIN = "https://clickhouse.example.com:8443"
# The address the origin's name resolves to: a public one that no test connects to.
PIN = ipaddress.IPv6Address("2600::20")
BINDING = SyncBinding(
    org="acme",
    namespace="team",
    name="wiki",
    source_id="source-1",
    reader="table",
    profile_digest="d" * 64,
    ref="docs",
    generation=1,
    selection="listed",
    changed_since=True,
    items=("*",),
)
# The columns every scripted profile maps, and the optional ones a test may add.
COLUMNS = {
    "id": "item_id",
    "title": "title",
    "body": "body",
    "link": "link",
    "updated_at": "changed_at",
}
OPTIONAL = {
    "date": "updated_at",
    "revision": "content_sha256",
    "tags": "tags",
    "deleted": "deleted",
    "private": "is_private",
    "fresh_until": "fresh_until",
    "container": "repository",
}
# A column a field profile keeps, as the body statement reads it: `name` AS kept_<n>.
_KEPT = re.compile(r"`(\w+)`\)? AS (kept_\d+)")
# 2026-01-05T00:00:00Z in milliseconds: the time of the first scripted row.
START_MS = 1_767_571_200_000
_UNESCAPES = {
    "\\\\": "\\",
    "\\t": "\t",
    "\\n": "\n",
    "\\r": "\r",
    "\\0": "\0",
    "\\b": "\b",
    "\\f": "\f",
}


def secret(path: Path, text: str) -> Path:
    """Write `text` to `path` as a secret file an operator mounts."""
    fresh = path.with_suffix(".next")
    fresh.write_text(text)
    fresh.chmod(0o400)
    fresh.replace(path)
    return path


def document(password_file: Path, *optional: str, **keys: Any) -> dict[str, Any]:
    """A table profile's JSON: the required columns, the `optional` ones, and `keys`
    over the rest."""
    return {
        "reader": "table",
        "origin": ORIGIN,
        "database": "feed",
        "table": "documents",
        "user": "reader",
        "password_file": str(password_file),
        "namespaces": ["team"],
        "columns": {**COLUMNS, **{name: OPTIONAL[name] for name in optional}},
        **keys,
    }


def profile(password_file: Path, *optional: str, **keys: Any) -> Profile:
    return parse_profile(json.dumps(document(password_file, *optional, **keys)).encode())


@dataclass
class Row:
    """One row of the scripted table. `at` and `date` are milliseconds since 1970. A
    value a test sets to None is a NULL of a Nullable column."""

    id: str
    at: int
    body: str | None = "text"
    title: str | None = ""
    link: str | None = ""
    date: int | None = START_MS
    revision: str | None = ""
    tags: list[Any] = field(default_factory=list)
    deleted: int = 0
    private: int | None = 0
    container: str = ""
    # The row's other columns, by name: only a field profile reads them.
    extra: dict[str, Any] = field(default_factory=dict)


def _json_size(values: list[Any]) -> int:
    """The bytes of the JSON ClickHouse's `toJSONString` writes for a tuple of the kept
    columns' `values`: compact, UTF-8 as it is, and a slash escaped. Half of a surrogate
    pair counts the three bytes the table holds."""
    written = json.dumps(values, ensure_ascii=False, separators=(",", ":"))
    return len(written.replace("/", "\\/").encode("utf-8", "surrogatepass"))


def _default(value: Any) -> Any:
    """`defaultValueOfArgumentType` of a value: its type's empty value, NULL for a NULL."""
    return None if value is None else type(value)()


def _unescaped(value: str) -> str:
    out, at = [], 0
    while at < len(value):
        pair = value[at : at + 2]
        if pair in _UNESCAPES:
            out.append(_UNESCAPES[pair])
            at += 2
        else:
            out.append(value[at])
            at += 1
    return "".join(out)


class Table(httpx.AsyncBaseTransport):
    """The table's ClickHouse: its rows, and what its session and its feed say."""

    def __init__(self, rows: list[Row] | None = None) -> None:
        self.rows = list(rows or [])
        # The session's `readonly` setting.
        self.readonly = "2"
        # Whether the newest `fresh_until` has passed.
        self.stale = False
        # Whether a connection to the origin fails.
        self.down = False
        # An answer sent in place of the n-th statement of a kind, counted from 1.
        self.instead: dict[tuple[str, int], httpx.Response] = {}
        self.requests: list[httpx.Request] = []
        # Every statement that was sent: its kind, its text and its parameters.
        self.sent: list[tuple[str, str, dict[str, str]]] = []
        self.resolved: list[str] = []

    def kinds(self) -> list[str]:
        return [kind for kind, _, _ in self.sent]

    def of(self, kind: str) -> list[dict[str, str]]:
        """The parameters of each statement of `kind`, in order."""
        return [values for sent, _, values in self.sent if sent == kind]

    async def resolve(self, host: str) -> ipaddress.IPv6Address:
        self.resolved.append(host)
        return PIN

    @staticmethod
    def _kind(statement: str) -> str:
        if "getSetting('readonly')" in statement:
            return "readonly"
        if " AS stale" in statement:
            return "stale"
        if " AS too_large" in statement:
            return "body"
        if "1 AS found" in statement:
            return "marks"
        assert "LIMIT {page_rows:UInt32}" in statement, statement
        return "listing"

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.down:
            raise httpx.ConnectError("connection refused")
        statement = request.content.decode()
        values = {
            name.removeprefix("param_"): _unescaped(value)
            for name, value in request.url.params.items()
            if name.startswith("param_")
        }
        kind = self._kind(statement)
        self.sent.append((kind, statement, values))
        instead = self.instead.pop((kind, self.kinds().count(kind)), None)
        if instead is not None:
            return instead
        rows = getattr(self, "_" + kind)(statement, values)
        # Escaped as ASCII: half of a surrogate pair in a row reads back as ClickHouse's
        # answer of its bytes does (`json.loads` with `surrogatepass`).
        answer = json.dumps({"meta": [], "data": rows, "rows": len(rows)})
        return httpx.Response(200, content=answer.encode())

    def _readonly(self, statement: str, values: dict[str, str]) -> list[dict[str, Any]]:
        return [{"readonly": self.readonly}]

    def _stale(self, statement: str, values: dict[str, str]) -> list[dict[str, Any]]:
        return [{"stale": int(self.stale), "newest": "2026-01-04 23:00:00.000"}]

    def _inside(self, values: dict[str, str]) -> list[Row]:
        return [row for row in self.rows if "item" not in values or row.container == values["item"]]

    @staticmethod
    def _marks_of(statement: str, row: Row) -> dict[str, Any]:
        marks: dict[str, Any] = {}
        if " AS revision" in statement:
            marks["revision"] = row.revision
        if " AS deleted" in statement:
            marks["deleted"] = row.deleted
        if " AS private" in statement:
            marks["private"] = row.private
        return marks

    def _listing(self, statement: str, values: dict[str, str]) -> list[dict[str, Any]]:
        seconds, _, fraction = values["at"].partition(".")
        after = (int(seconds) * 1000 + int(fraction), values["id"])
        found = sorted(
            (row for row in self._inside(values) if (row.at, row.id) > after),
            key=lambda row: (row.at, row.id),
        )
        return [
            {"id": row.id, "at": str(row.at), **self._marks_of(statement, row)}
            for row in found[: int(values["page_rows"])]
        ]

    def _one(self, values: dict[str, str]) -> Row | None:
        found = [row for row in self._inside(values) if row.id == values["id"]]
        return max(found, key=lambda row: row.at) if found else None

    def _body(self, statement: str, values: dict[str, str]) -> list[dict[str, Any]]:
        row = self._one(values)
        if row is None:
            return []
        bound = int(values["text_bytes"])
        date = row.date if ".`updated_at`" in statement else row.at
        answer = {
            "at": str(row.at),
            "date": None if date is None else str(date),
            **self._marks_of(statement, row),
        }
        if " AS kept_" in statement:
            named = {COLUMNS["id"]: row.id, "title": row.title, "body": row.body, "link": row.link}
            named = {**named, "tags": row.tags, **row.extra}
            kept = [(name, named[name], alias) for name, alias in _KEPT.findall(statement)]
            assert "length(toJSONString(tuple(" in statement, statement
            too_large = _json_size([value for _, value, _ in kept]) > bound
            answer["too_large"] = int(too_large)
            answer.update({alias: _default(v) if too_large else v for _, v, alias in kept})
            return [answer]
        # `length` counts the bytes the table holds, half of a surrogate pair's three too.
        held = None if row.body is None else row.body.encode("utf-8", "surrogatepass")
        too_large = held is not None and len(held) > bound
        body = "" if too_large else row.body
        answer["too_large"] = int(too_large)
        answer.update(title=row.title, body=body, link=row.link)
        if " AS tags" in statement:
            answer["tags"] = row.tags
        return [answer]

    def _marks(self, statement: str, values: dict[str, str]) -> list[dict[str, Any]]:
        row = self._one(values)
        return [] if row is None else [{"found": 1, **self._marks_of(statement, row)}]

    def source(self, held: Profile, **options: Any) -> TableSource:
        """The reader class of `held` over this table."""
        return TableSource(held, **{"transport": self, "resolve": self.resolve, **options})

    def reader(self, held: Profile, binding: SyncBinding = BINDING, **options: Any) -> SourceReader:
        """One turn's reader."""
        return self.source(held, **options).reader(binding)
