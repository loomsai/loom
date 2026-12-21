"""A reader that keeps a copy of the documents a team holds in a ClickHouse table of its
own: one row a document, read over ClickHouse's HTTP interface.

The profile names the origin, the table, the columns and what the reader may serve, and
the rules below hold for every statement; no claim, setting or variable relaxes one:

- A binding is served only for a namespace the profile names and, with a `container`
  column, for one item the profile names; any other is refused before any request.
- Only the profile's origin is asked: its name is resolved once a turn, every statement
  of the turn goes to that one address, and no redirect is followed. The address is
  public unless the profile allows a private one, and the origin is https unless the
  address is this machine's.
- The session is read-only: a turn starts by reading the session's `readonly` setting,
  and any value but 2 ends it.
- Every statement after that one is a `SELECT` built from the profile's names alone,
  with a time limit and bounds on its result that throw. A value is a parameter the
  ClickHouse server parses, never a part of the statement.
- The password is read from its file at each turn and sent in a header.

A row marked deleted, or marked private while the profile does not allow private rows,
is reported gone and never read.

A profile with `fields` reads a row as a record of the columns its keep paths name, and
no other, through the field profile (`field_profile`): the copy's title, link, tags and
text are the record's columns of those names after the profile, the text its rendering
when the body column is not kept. A row whose kept columns take more than
MAX_TEXT_BYTES together as JSON, as ClickHouse's `toJSONString` writes them, refuses with
`too_large`, and one the profile cannot be applied to with `profile_refused`. The row's
id, times and revision are the listing's, read whatever the profile keeps.
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import json
import logging
import re
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Annotated, Any, ClassVar, Literal
from urllib.parse import urlsplit

import httpx
from pydantic import Field, StringConstraints, model_validator

from .. import budget
from .._mcp_transport import AddressResolutionError, _is_public, resolve_public_address
from .._startup import Strict, read_token
from .._syntax import utf8_size, visible_ascii
from ..field_profile import FieldCounts, FieldsSpec, NonFinite, TooLarge, Unappliable, render
from ..sync_binding import SyncBinding
from ..sync_types import Listed, Page, ReaderError, SourceReader, SyncDocument

if TYPE_CHECKING:
    from ..service_backend import Profile

log = logging.getLogger(__name__)

# The item of a source over a table without a `container` column: the whole table.
WHOLE_TABLE = "*"
# How far before its checkpoint a listing starts, in milliseconds: a row written
# slightly out of order is inside the next listing.
LOOKBACK_MS = 60_000
# The pages one call lists; the next turn goes on from the checkpoint.
PAGES_PER_CALL = 1000
# The seconds one statement may run at the table's ClickHouse.
STATEMENT_SECONDS = 30
# The bytes of one statement's result at the table's ClickHouse, and of its answer here.
MAX_RESULT_BYTES = 64 * 1024 * 1024
# The bytes of text a copy may have: a longer body is not read.
MAX_TEXT_BYTES = 4_000_000
# The longest id a copy is stored under, in bytes: a row with a longer one is not listed.
MAX_ID_BYTES = 2048
# The put's bounds on the tags of one upload, and the prefixes of the tags it sets itself.
MAX_TAGS = 32
MAX_TAG_CHARS = 64
RESERVED_TAG_PREFIXES = ("source:", "source-id:", "source-kind:")
# How long a statement waits for a connection, and for the next bytes of an answer.
REQUEST_TIMEOUT_S = 30.0

_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
_Address = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str], Awaitable[_Address | None]]
# A database, table or column name: it is written into a statement, so it is a plain
# identifier and nothing else.
_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_Name = Annotated[str, StringConstraints(pattern=_NAME.pattern)]
_Label = Annotated[str, StringConstraints(min_length=1, max_length=MAX_ID_BYTES)]
# What a parameter's text escapes: ClickHouse reads it as an escaped value.
_ESCAPES = str.maketrans(
    {"\\": "\\\\", "\t": "\\t", "\n": "\\n", "\r": "\\r", "\0": "\\0", "\b": "\\b", "\f": "\\f"}
)


class _Columns(Strict):
    """The table's columns by what they hold. `id`, `title`, `body` and `link` are
    strings, `updated_at` is a time of at most millisecond precision that every write
    of a row moves forward, and `container` is a string."""

    id: _Name
    title: _Name
    body: _Name
    link: _Name
    updated_at: _Name
    # The document's own date; `updated_at` without one.
    date: _Name | None = None
    # What names the row's content; `updated_at` without one.
    revision: _Name | None = None
    # An array of strings.
    tags: _Name | None = None
    # Not 0 for a row that is gone, and for a row only a restricted audience may read;
    # a NULL `private` reads as private.
    deleted: _Name | None = None
    private: _Name | None = None
    # A time: once the newest one has passed, the table is stale.
    fresh_until: _Name | None = None
    # What splits the table into the items of its sources.
    container: _Name | None = None


class _Config(Strict):
    """A table profile's own keys."""

    database: _Name
    table: _Name
    final: bool = False
    user: Annotated[str, StringConstraints(min_length=1, max_length=256)]
    password_file: str
    # The namespaces a source of this profile may be assigned in.
    namespaces: Annotated[tuple[_Label, ...], Field(min_length=1, max_length=64)]
    # The values of `container` a source of this profile may read, one a source.
    items: Annotated[tuple[_Label, ...], Field(max_length=1000)] = ()
    columns: _Columns
    body_format: Literal["text", "markdown"] = "text"
    allow_private: bool = False
    allow_private_address: bool = False
    page_rows: Annotated[int, Field(ge=1, le=10_000)] = 1000
    # The columns of a row that may leave the worker, and how they are redacted.
    fields: FieldsSpec | None = None

    @model_validator(mode="after")
    def _admitted(self) -> _Config:
        if not Path(self.password_file).is_absolute() or not visible_ascii(self.user, 256):
            raise ValueError("a table profile names a user and an absolute password file")
        if bool(self.items) != (self.columns.container is not None):
            raise ValueError("a table profile names its items with a container column only")
        if self.fields is not None and not all(
            _NAME.fullmatch(name) for name in self.fields.profile.columns()
        ):
            # Each is written into the statement.
            raise ValueError("a table profile keeps columns by their names")
        return self


class _Statements:
    """The statements of a profile, built once from its names. A column is written
    with its database and table, so a name the profile maps never reads as one of a
    statement's own aliases. Each statement ends in `FORMAT JSON`, whose answer parses
    only when it was written to its end."""

    def __init__(self, config: _Config) -> None:
        columns = config.columns
        source = f"`{config.database}`.`{config.table}`"
        table = source + (" FINAL" if config.final else "")

        def column(name: str) -> str:
            return f"{source}.`{name}`"

        def milliseconds(name: str) -> str:
            # The text of a time's milliseconds since 1970, whatever the time zone of
            # the column or of the server.
            return f"toString(toUnixTimestamp64Milli(toDateTime64({column(name)}, 3)))"

        marks = [
            f"{column(mapped)} != 0 AS {name}"
            for name, mapped in (("deleted", columns.deleted), ("private", columns.private))
            if mapped is not None
        ]
        revision = [f"toString({column(columns.revision)}) AS revision"] if columns.revision else []
        within = f"{column(columns.container)} = {{item:String}}" if columns.container else ""
        inside = f" AND {within}" if within else ""
        key, at, body = column(columns.id), column(columns.updated_at), column(columns.body)
        listed = [f"{key} AS id", f"{milliseconds(columns.updated_at)} AS at", *revision, *marks]
        self.listing = (
            f"SELECT {', '.join(listed)} FROM {table} "
            f"WHERE ({at}, {key}) > ({{at:DateTime64(3)}}, {{id:String}}){inside} "
            f"AND length({key}) BETWEEN 1 AND {{id_bytes:UInt32}} "
            f"ORDER BY {at}, {key} LIMIT {{page_rows:UInt32}} FORMAT JSON"
        )
        if config.fields is None:
            self.kept: tuple[str, ...] = ()
            over = f"length({body}) > {{text_bytes:UInt64}}"
            content = [
                f"{column(columns.title)} AS title",
                f"if({over}, '', {body}) AS body",
                f"{column(columns.link)} AS link",
                *([f"{column(columns.tags)} AS tags"] if columns.tags else []),
            ]
        else:
            # A profile's record: each column it keeps, the n-th as `kept_<n>`; no other
            # content column is read. A row whose kept columns, written as JSON together,
            # pass the text bound is read with each at its type's default. The answer
            # writes the same JSON with the indentation of nested values added, so it
            # passes MAX_RESULT_BYTES, sixteen times the bound, only for a value nested
            # more than twenty levels deep; `byteSize` bounds no answer, as an enum's
            # name or an empty tuple takes more JSON than memory. The body is one of them
            # when kept, and one not kept is no copy's text, whatever its length.
            self.kept = config.fields.profile.columns()
            kept = [column(name) for name in self.kept]
            over = f"length(toJSONString(tuple({', '.join(kept)}))) > {{text_bytes:UInt64}}"
            content = [
                f"if({over}, defaultValueOfArgumentType({value}), {value}) AS kept_{n}"
                for n, value in enumerate(kept)
            ]
        read = [
            f"{over} AS too_large",
            f"{milliseconds(columns.updated_at)} AS at",
            f"{milliseconds(columns.date or columns.updated_at)} AS date",
            *revision,
            *content,
            *marks,
        ]
        # The newest row of the key: a table that is not read `FINAL` may hold a row twice.
        one = f"FROM {table} WHERE {key} = {{id:String}}{inside} ORDER BY {at} DESC LIMIT 1"
        self.body = f"SELECT {', '.join(read)} {one} FORMAT JSON"
        self.marks = f"SELECT {', '.join(['1 AS found', *marks])} {one} FORMAT JSON"
        self.stale = ""
        if columns.fresh_until:
            fresh = column(columns.fresh_until)
            self.stale = (
                f"SELECT count() > 0 AND max({fresh}) < now() AS stale, "
                f"toString(max({fresh})) AS newest FROM {table}"
                + (f" WHERE {within}" if within else "")
                + " FORMAT JSON"
            )


async def _any_address(host: str) -> _Address | None:
    """The first address of `host`, public or not: the resolver of a profile that
    allows a private address."""
    try:
        return ipaddress.ip_address(host)
    except ValueError:
        pass
    found = await asyncio.get_running_loop().getaddrinfo(host, None, type=socket.SOCK_STREAM)
    try:
        return ipaddress.ip_address(found[0][4][0]) if found else None
    except ValueError:
        return None


class _Session:
    """The statements of one turn, one at a time. Before the first, the password file
    is read, the origin's name is resolved to the one address the turn asks, and the
    session's `readonly` setting is read. A failure raises `ReaderError`."""

    def __init__(
        self,
        origin: str,
        config: _Config,
        transport: httpx.AsyncBaseTransport,
        resolve: Resolver,
    ) -> None:
        self._url = httpx.URL(origin)
        self._config, self._transport, self._resolve = config, transport, resolve
        self._pinned: httpx.URL | None = None
        self._password = ""

    async def rows(
        self, statement: str, values: dict[str, str], *, most: int, deadline: float
    ) -> list[dict[str, Any]]:
        """The rows `statement` answers, at most `most`, with `values` as its
        parameters. `deadline` is on the running loop's clock, and nothing is sent
        once it has passed."""
        if asyncio.get_running_loop().time() >= deadline:
            raise ReaderError("timeout")
        try:
            async with asyncio.timeout_at(deadline):
                if self._pinned is None:
                    self._pinned = await self._start()
                return await self._send(self._pinned, statement, values, most)
        except (TimeoutError, httpx.TimeoutException):
            raise ReaderError("timeout") from None
        except AddressResolutionError as error:
            code: Literal["timeout", "upstream_unavailable"] = (
                "timeout" if error.code == "timeout" else "upstream_unavailable"
            )
            raise ReaderError(code) from None
        except (httpx.HTTPError, OSError):
            raise ReaderError("upstream_unavailable") from None

    async def _start(self) -> httpx.URL:
        """The origin at the one address this turn asks, once the session there was
        shown to be read-only."""
        try:
            self._password = read_token(Path(self._config.password_file))
        except OSError:
            raise ReaderError("reconnect_required") from None
        address = await self._resolve(self._url.host)
        # A name with no address, an address inside a private network the profile does
        # not allow, and a plain-text origin that is not this machine are no origin to ask.
        if (
            address is None
            or not (self._config.allow_private_address or _is_public(address))
            or not (self._url.scheme == "https" or address.is_loopback)
        ):
            raise ReaderError("upstream_unavailable")
        pinned = self._url.copy_with(host=str(address))
        # Sent without a statement's limits: a session at 1 may set none, and it has
        # to answer this to be refused for what it is.
        found = await self._send(
            pinned,
            "SELECT toString(getSetting('readonly')) AS readonly FORMAT JSON",
            {},
            1,
            bounded=False,
        )
        # 0 is a user that can write; 1 is one that cannot set a statement's limits.
        if [row.get("readonly") for row in found] != ["2"]:
            raise ReaderError("tool_not_allowed")
        return pinned

    async def _send(
        self,
        pinned: httpx.URL,
        statement: str,
        values: dict[str, str],
        most: int,
        *,
        bounded: bool = True,
    ) -> list[dict[str, Any]]:
        limits = {
            "max_execution_time": str(STATEMENT_SECONDS),
            "timeout_overflow_mode": "throw",
            "max_result_rows": str(most),
            "max_result_bytes": str(MAX_RESULT_BYTES),
            "result_overflow_mode": "throw",
        }
        query = {
            **(limits if bounded else {}),
            **{f"param_{name}": value.translate(_ESCAPES) for name, value in values.items()},
        }
        request = httpx.Request(
            "POST",
            pinned,
            params=query,
            content=statement.encode(),
            headers={
                "host": self._url.netloc.decode("ascii"),
                "x-clickhouse-user": self._config.user,
                "x-clickhouse-key": self._password,
                "content-type": "text/plain; charset=utf-8",
                "accept-encoding": "identity",
            },
            extensions={
                "timeout": dict.fromkeys(("connect", "read", "write", "pool"), REQUEST_TIMEOUT_S),
                "sni_hostname": self._url.host,
            },
        )
        response = await self._transport.handle_async_request(request)
        try:
            status, headers = response.status_code, response.headers
            if status == 429 or (status == 503 and "retry-after" in headers):
                raise ReaderError("rate_limited", observation=budget.observation(status, headers))
            if (
                status != 200
                or headers.get("content-encoding", "identity").strip().lower() != "identity"
                or not isinstance(response.stream, httpx.AsyncByteStream)
            ):
                # A refusal and a redirect carry no rows, and neither is followed.
                raise ReaderError("upstream_unavailable")
            body = bytearray()
            async for chunk in response.stream:
                body += chunk
                if len(body) > MAX_RESULT_BYTES:
                    raise ReaderError("upstream_unavailable")
        finally:
            await response.aclose()
        return _rows(bytes(body))


def _rows(body: bytes) -> list[dict[str, Any]]:
    """The rows of a `FORMAT JSON` answer. One that was cut, that an exception ended or
    that names another count of rows than it holds parses to no rows at all."""
    try:
        answer = json.loads(body)
    except (ValueError, RecursionError):
        raise ReaderError("upstream_unavailable") from None
    rows = answer.get("data") if isinstance(answer, dict) else None
    if (
        not isinstance(rows, list)
        or "exception" in answer
        or answer.get("rows") != len(rows)
        or not all(isinstance(row, dict) for row in rows)
    ):
        raise ReaderError("upstream_unavailable")
    return rows


def _encode(at: int, key: str, *, more: bool, whole: bool) -> str:
    """The checkpoint after the row `(at, key)`: `more` while its listing has pages
    left, `whole` when that listing began at the table's start. The id is written in
    base64, four characters for three bytes whatever it holds, so the checkpoint of an
    id of MAX_ID_BYTES fits the 4096 bytes a commit takes; as a JSON string, a quote
    doubles and a control character grows sixfold."""
    held = base64.b64encode(key.encode()).decode("ascii")
    return json.dumps({"at": at, "id": held, "more": more, "whole": whole}, separators=(",", ":"))


def _decode(checkpoint: str | None) -> tuple[int, str, bool, bool]:
    """A checkpoint's time, id, `more` and `whole`. One this reader did not write
    starts the listing at the table's start, which is always a listing it may make."""
    start = 0, "", False, False
    try:
        data = json.loads(checkpoint) if checkpoint and len(checkpoint) <= 4096 else None
    except (ValueError, RecursionError):
        return start
    if (
        not isinstance(data, dict)
        or set(data) != {"at", "id", "more", "whole"}
        or type(data["at"]) is not int
        or not 0 <= data["at"] < 10**15
        or not isinstance(data["id"], str)
        or type(data["more"]) is not bool
        or type(data["whole"]) is not bool
    ):
        return start
    try:
        key = base64.b64decode(data["id"], validate=True).decode()
    except ValueError:
        return start
    return data["at"], key, data["more"], data["whole"]


def _stamp(at: int) -> str:
    """Milliseconds since 1970 as a parameter of type `DateTime64(3)`: seconds and a
    fraction, which reads the same in every time zone."""
    return f"{at // 1000}.{at % 1000:03d}"


def _milliseconds(value: object) -> int | None:
    """A time a statement answered as the text of its milliseconds; None for a NULL,
    a time before 1970 and anything that is no such text."""
    try:
        at = int(value) if isinstance(value, str) else -1
    except ValueError:
        return None
    return at if 0 <= at < 10**15 else None


def _time(at: int | None) -> str:
    """The time with its offset; '' for no time."""
    return "" if at is None else (_EPOCH + timedelta(milliseconds=at)).isoformat()


def _text(row: dict[str, Any], name: str) -> str:
    """A string of a row; '' for a NULL and for a value of another type."""
    value = row.get(name)
    return value if isinstance(value, str) else ""


def _key(row: dict[str, Any]) -> str | None:
    """The id a listing answered; None for one a checkpoint cannot hold: no string,
    an empty one, or text that is no UTF-8 (half of a surrogate pair)."""
    key = _text(row, "id")
    return key if key and utf8_size(key) is not None else None


def _link(link: str) -> str:
    """The link when a copy may store it, by the put's rule: https, with a host and no
    user name, and no backslash, space or control character."""
    if "\\" in link or any(c.isspace() or ord(c) < 32 or ord(c) == 127 for c in link):
        return ""
    try:
        parsed = urlsplit(link)
        kept = parsed.scheme == "https" and parsed.hostname and parsed.username is None
    except ValueError:
        return ""
    return link if kept else ""


def kept_tags(values: object) -> tuple[tuple[str, ...], int]:
    """The tags of a row an upload may carry, each once and in the row's order, and
    how many were left out: a tag that is no string, is empty or over the put's
    length, starts with a prefix the put sets itself, or comes after the put's count."""
    found = values if isinstance(values, list) else []
    tags = list(dict.fromkeys(tag for tag in found if isinstance(tag, str)))
    kept = [
        tag
        for tag in tags
        if 0 < len(tag) <= MAX_TAG_CHARS and not tag.casefold().startswith(RESERVED_TAG_PREFIXES)
    ][:MAX_TAGS]
    strings = sum(isinstance(tag, str) for tag in found)
    return tuple(kept), len(found) - strings + len(tags) - len(kept)


def _revision(row: dict[str, Any], at: int) -> str:
    """What names the row's content: its `revision` column, and its time when the
    profile maps none or the row's is empty or NULL."""
    return _text(row, "revision") or str(at)


class TableReader:
    """One turn of one table source. What it listed is its evidence."""

    # A database answers no rate limit for the turn to learn from: the turn paces it
    # only to a rate a namespace admin declared for the source.
    budgeted: ClassVar[bool] = False

    def __init__(
        self,
        config: _Config,
        statements: _Statements,
        session: _Session,
        binding: SyncBinding,
        *,
        pages_per_call: int = PAGES_PER_CALL,
    ) -> None:
        self._config, self._statements, self._session = config, statements, session
        self._item = {"item": binding.items[0]} if config.columns.container else {}
        # The source as a log line names it: its namespace and name.
        self._source = f"{binding.namespace}/{binding.name}"
        self._pages_per_call = pages_per_call
        # Whether this reader's listing read a page: without one, nothing shows that
        # the table still answers for the item.
        self._readable = False
        self._profile = config.fields.profile if config.fields is not None else None
        # The profile each row is read through, '' for none, and what it did over the
        # turn's fetches (`sync_types.Profiled`).
        self.fields_digest = self._profile.digest if self._profile is not None else ""
        self.field_counts = FieldCounts()

    def _hidden(self, row: dict[str, Any]) -> bool:
        """Whether the row is gone for this source: marked deleted, or marked private
        while the profile does not allow private rows. A mapped private mark that is
        NULL names no audience, so it reads as private."""
        return bool(row.get("deleted")) or (
            row.get("private", 0) != 0 and not self._config.allow_private
        )

    async def _refuse_stale(self, deadline: float) -> None:
        """End the turn when the newest `fresh_until` of the item's rows has passed, by
        the clock of the table's ClickHouse: what feeds the table has stopped, so its
        rows show nothing about the documents now."""
        if not self._statements.stale:
            return
        found = await self._session.rows(
            self._statements.stale, self._item, most=1, deadline=deadline
        )
        if len(found) != 1 or found[0].get("stale"):
            newest = found[0].get("newest") if found else None
            log.warning(
                "table source is stale: source=%r fresh_until=%s",
                self._source,
                newest if isinstance(newest, str) else "",
            )
            raise ReaderError("upstream_unavailable")

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]:
        """The table's rows by `(updated_at, id)`, a `Page` per `page_rows`. A full
        call lists from the table's start, or goes on with the full listing its
        checkpoint left unfinished; any other call goes on from an unfinished
        checkpoint, or lists from LOOKBACK_MS before a finished one. Only a listing one
        call read from the table's start to its end is complete."""
        at, key, more, whole = _decode(checkpoint)
        # The next listing by time starts before the newest row any listing named.
        newest = at
        resumed = more and (whole or not full)
        if not resumed:
            at, key = (0, "") if full else (max(0, at - LOOKBACK_MS), "")
            whole = at == 0
        await self._refuse_stale(deadline)
        for _ in range(self._pages_per_call):
            values = {
                "at": _stamp(at),
                "id": key,
                "id_bytes": str(MAX_ID_BYTES),
                "page_rows": str(self._config.page_rows),
                **self._item,
            }
            found = await self._session.rows(
                self._statements.listing, values, most=self._config.page_rows, deadline=deadline
            )
            self._readable = True
            start = (at, key)
            items: list[Listed] = []
            gone: list[str] = []
            for row in found:
                listed_at, listed_id = _milliseconds(row.get("at")), _key(row)
                if listed_at is None or listed_id is None:
                    # The statement answers a time and an id for every row: without
                    # them the cursor cannot pass the row.
                    raise ReaderError("upstream_unavailable")
                if (listed_at, listed_id) == (at, key):
                    continue  # a second row of one key
                if (listed_at, listed_id) < (at, key):
                    # The table's order is not the cursor's, as with a time column
                    # finer than a millisecond: no listing would name this row.
                    raise ReaderError("protocol")
                at, key = listed_at, listed_id
                if self._hidden(row):
                    gone.append(listed_id)
                else:
                    # A revision that is no UTF-8 names nothing: the row is listed
                    # without one, so the engine fetches it and the fetch refuses it.
                    revision = _revision(row, listed_at)
                    if utf8_size(revision) is None:
                        revision = ""
                    items.append(Listed(listed_id, revision, _time(listed_at), "", ""))
            if len(found) < self._config.page_rows:
                closed = _encode(max(newest, at), "", more=False, whole=False)
                yield Page(items, gone, closed, whole and not resumed)
                return
            if (at, key) == start:
                # A page of rows the cursor does not pass: the listing would not end.
                raise ReaderError("protocol")
            yield Page(items, gone, _encode(at, key, more=True, whole=whole), False, more=True)

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        values = {"id": document_id, "text_bytes": str(MAX_TEXT_BYTES), **self._item}
        found = await self._session.rows(self._statements.body, values, most=1, deadline=deadline)
        # A row that left the item, or that is now marked deleted or private, is no
        # document; `removed` is the call that reports it gone.
        if not found or self._hidden(found[0]):
            raise ReaderError("protocol")
        row = found[0]
        if row.get("too_large"):
            raise ReaderError("too_large")
        updated = _milliseconds(row.get("at"))
        content, mime_type = self._content(row)
        body = content.get("body")
        if not isinstance(body, str) or updated is None:
            # A NULL body is this row's defect: the engine counts `protocol` against
            # the one document, and the rows listed after it are still read. A NULL
            # title, link, date or revision reads as none.
            raise ReaderError("protocol")
        # The statement bounds the body, or a profile's kept columns together as JSON,
        # by MAX_TEXT_BYTES, and `render` bounds a rendering, each by the bytes the table
        # holds. Half of a surrogate pair, which an answer carries as those bytes, is no
        # text: in the body or any other value the document keeps it is this row's
        # defect, as a NULL body is.
        title = _text(content, "title") or document_id
        link = _link(_text(content, "link"))
        revision = _revision(row, updated)
        tags, left_out = kept_tags(content.get("tags"))
        if any(utf8_size(value) is None for value in (body, title, link, revision, *tags)):
            raise ReaderError("protocol")
        if left_out:
            log.info("table source left out tags: source=%r tags=%d", self._source, left_out)
        return SyncDocument(
            id=document_id,
            title=title,
            text=body,
            link=link,
            revision=revision,
            modified_at=_time(_milliseconds(row.get("date"))),
            tags=tags,
            mime_type=mime_type,
            fields_digest=self.fields_digest,
        )

    def _content(self, row: dict[str, Any]) -> tuple[dict[str, Any], str]:
        """The row's title, body, link and tags, and the body's media type. Through a
        profile they are the profiled record's columns of those names, the body its
        rendering when the body column is not in it as text."""
        markdown = "text/markdown" if self._config.body_format == "markdown" else "text/plain"
        if self._profile is None:
            return row, markdown
        record = {name: row.get(f"kept_{n}") for n, name in enumerate(self._statements.kept)}
        try:
            profiled = self._profile.apply(record, self.field_counts)
        except Unappliable:
            raise ReaderError("profile_refused") from None
        columns = self._config.columns
        content = {
            "title": profiled.get(columns.title),
            "link": profiled.get(columns.link),
            "tags": profiled.get(columns.tags) if columns.tags else None,
            "body": profiled.get(columns.body),
        }
        if not isinstance(content["body"], str):
            try:
                content["body"] = render(profiled, MAX_TEXT_BYTES)
            except TooLarge:
                raise ReaderError("too_large") from None
            except NonFinite:
                raise ReaderError("protocol") from None
            markdown = "text/plain"
        return content, markdown

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        """Whether the table still serves the row to this source. `gone` needs a row
        the table marks deleted or private and a listing this reader read before it; a
        row that is absent is `unknown`. The server's rate limit raises `rate_limited`,
        which ends the turn as at any step; every other failure is `unknown`."""
        if not self._readable:
            return "unknown"
        try:
            found = await self._session.rows(
                self._statements.marks, {"id": document_id, **self._item}, most=1, deadline=deadline
            )
        except ReaderError as e:
            if e.code == "rate_limited":
                raise
            return "unknown"
        if not found:
            return "unknown"
        return "gone" if self._hidden(found[0]) else "present"


class TableSource:
    """The reader class of a table profile: `{"reader": "table", "origin": ...}` and the
    keys of `_Config`. A profile without an origin, with a credential file, with a
    name that is no plain identifier or with a key or value outside `_Config` raises
    `ValueError`.

    `transport` and `resolve` are what the statements are sent with and the origin's
    name resolved with, and `pages_per_call` is the pages one call lists. The worker
    passes none, so every profile gets a transport that reads no proxy setting, the
    resolver its `allow_private_address` asks for and PAGES_PER_CALL; a test passes
    its own. `sleep` is taken as `ReaderClass` asks and never called: a statement
    waits for no delay after the one before it."""

    def __init__(
        self,
        profile: Profile,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolve: Resolver | None = None,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        pages_per_call: int = PAGES_PER_CALL,
    ) -> None:
        upstream = profile.upstream
        if upstream is None or upstream.sends_credential:
            raise ValueError("a table profile names an origin and no credential file")
        self._config = _Config.model_validate_json(json.dumps(dict(profile.config)))
        self._statements = _Statements(self._config)
        self._origin = upstream.origin
        self._transport = transport
        self._resolve = resolve or (
            _any_address if self._config.allow_private_address else resolve_public_address
        )
        # Whether the transport is this class's to build and to close.
        self._owns_transport = transport is None
        self._pages_per_call = pages_per_call

    async def aclose(self) -> None:
        """Close the transport this class built. One it was given stays open."""
        if self._owns_transport and self._transport is not None:
            transport, self._transport = self._transport, None
            await transport.aclose()

    def reader(self, binding: SyncBinding) -> SourceReader:
        config = self._config
        allowed = config.items if config.columns.container else (WHOLE_TABLE,)
        if (
            binding.namespace not in config.namespaces
            or binding.selection != "listed"
            or len(binding.items) != 1
            or binding.items[0] not in allowed
        ):
            # The profile was approved for other namespaces or other items.
            raise ReaderError("tool_not_allowed")
        if self._transport is None:
            # Built on the first turn: `--check` opens nothing.
            self._transport = httpx.AsyncHTTPTransport(retries=0, trust_env=False)
        session = _Session(self._origin, config, self._transport, self._resolve)
        return TableReader(
            config, self._statements, session, binding, pages_per_call=self._pages_per_call
        )
