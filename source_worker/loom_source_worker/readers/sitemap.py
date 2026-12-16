"""A reader that keeps a copy of a public documentation site from its sitemap.

The profile names one https origin, and that origin is the reader's whole reach. The
rules below hold for every request and no profile key, setting or variable relaxes one:

- Only the profile's origin is asked: a `<loc>` on another origin is not listed, and no
  redirect is followed.
- The origin's name is resolved once a turn, and every request of the turn goes to
  that one address, which must be public.
- One request is open at a time, with the profile's delay before the next.
- An answer is read in pieces up to its bound and cut there; a compressed answer is
  refused, so the bound counts the bytes that are parsed.
- A sitemap with a document type declaration or an entity declaration is refused
  before anything is expanded, and a sitemap index is followed one level.
- A page `robots.txt` disallows for the reader's agent is neither listed nor fetched,
  and a sitemap file it disallows is not requested.

The reader sends no credential and no cookie, reads only `text/html` pages the sitemap
names, and reports a removal only on the origin's own not-found answer.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Annotated, Literal, NoReturn
from urllib.parse import unquote
from xml.parsers import expat

import httpx
from pydantic import Field

from .._mcp_transport import AddressResolutionError, _is_public, resolve_public_address
from .._startup import Strict
from .._syntax import MAX_METADATA_BYTES, https_origin, visible_ascii
from ..sync_binding import SyncBinding
from ..sync_types import Listed, Page, ReaderError, SourceReader, SyncDocument
from .html_text import to_markdown

if TYPE_CHECKING:
    from ..service_backend import Profile

# The reader's name in `User-Agent`, and the agent `robots.txt` rules are read for.
AGENT = "loom-source-worker"
# The bytes read of one sitemap file and the entries taken from it: the bounds the
# sitemap protocol sets on a file.
MAX_SITEMAP_BYTES = 50 * 1024 * 1024
MAX_SITEMAP_ENTRIES = 50_000
# The bytes read of `robots.txt`, and the rules kept for the reader's agent.
MAX_ROBOTS_BYTES = 500 * 1024
MAX_ROBOTS_RULES = 1000
# The sitemap files one call reads; the next turn goes on from the checkpoint.
FILES_PER_CALL = 50
# The listed pages one `Page` carries, so a turn that is cut repeats few of them.
PAGE_ITEMS = 100
# The shortest delay a profile may set between two requests, in milliseconds.
MIN_DELAY_MS = 200
# How long a request waits for a connection, and for the next bytes of an answer.
REQUEST_TIMEOUT_S = 30.0
# The characters of a tag a put stores at most; an upload with a longer one is refused.
MAX_TAG_CHARS = 64
# The character sets a page may declare; any other is not decoded.
_CHARSETS = {
    "utf-8": "utf-8",
    "utf8": "utf-8",
    "us-ascii": "ascii",
    "iso-8859-1": "iso-8859-1",
    "latin1": "iso-8859-1",
    "windows-1252": "cp1252",
}

_Address = ipaddress.IPv4Address | ipaddress.IPv6Address
Resolver = Callable[[str], Awaitable[_Address | None]]


class _Config(Strict):
    """A sitemap profile's own keys. Every path starts with one `/`."""

    sitemap_path: str = "/sitemap.xml"
    # A page is listed when its path starts with one of these and with none of those.
    include_prefixes: Annotated[tuple[str, ...], Field(min_length=1, max_length=64)] = ("/",)
    exclude_prefixes: Annotated[tuple[str, ...], Field(max_length=64)] = ()
    # The pages one listing names at most; a listing that reaches it is not complete.
    max_pages: Annotated[int, Field(ge=1, le=50_000)]
    # The bytes read of one page; a longer page is not copied.
    max_page_bytes: Annotated[int, Field(ge=1, le=4_000_000)]
    # The wait before each request after a turn's first, in milliseconds.
    delay_ms: Annotated[int, Field(ge=MIN_DELAY_MS, le=60_000)] = MIN_DELAY_MS
    # The leading path segments a page is tagged with, a `path:<segment>` tag each; 0
    # sends no tag.
    path_tag_segments: Annotated[int, Field(ge=0, le=3)] = 0


def _is_path(value: str) -> bool:
    """Whether `value` is a request path at an origin: one `/`, then visible ASCII
    with no backslash, no fragment and, once decoded, no `.` or `..` segment."""
    if not visible_ascii(value, MAX_METADATA_BYTES) or not value.startswith("/"):
        return False
    if value.startswith("//") or "\\" in value or "#" in value:
        return False
    decoded = unquote(value.split("?", 1)[0])
    return "\\" not in decoded and not {".", ".."} & set(decoded.split("/"))


@dataclass(frozen=True)
class _Rule:
    """One `Allow` or `Disallow` line: its path, split at each `*`, and whether a
    closing `$` ties it to the path's end."""

    allow: bool
    parts: tuple[str, ...]
    anchored: bool
    length: int

    def matches(self, path: str) -> bool:
        first, *rest = self.parts
        if not path.startswith(first):
            return False
        if not rest:
            return not self.anchored or len(path) == len(first)
        at = len(first)
        for part in rest[:-1]:
            found = path.find(part, at)
            if found < 0:
                return False
            at = found + len(part)
        if self.anchored:
            return len(path) - len(rest[-1]) >= at and path.endswith(rest[-1])
        return path.find(rest[-1], at) >= 0


def robots_rules(text: str) -> list[_Rule]:
    """The rules `robots.txt` holds for this reader: those of the groups that name its
    agent, and those of the `*` groups when none does. A group that names the agent
    and sets no rule leaves every path to the reader."""
    groups: dict[str, list[_Rule]] = {}
    agents: list[str] = []
    ruled = False
    for line in text.splitlines():
        key, colon, value = line.split("#", 1)[0].partition(":")
        key, value = key.strip().lower(), unquote(value.strip())
        if not colon:
            continue
        if key == "user-agent":
            if ruled:
                # A rule line ended the group before this one.
                agents, ruled = [], False
            agents.append(value.lower())
            groups.setdefault(value.lower(), [])
        elif key in ("allow", "disallow"):
            ruled = True
            if value:
                parts = tuple(value.removesuffix("$").split("*"))
                rule = _Rule(key == "allow", parts, value.endswith("$"), len(value))
                for agent in agents:
                    groups.setdefault(agent, []).append(rule)
    return groups.get(AGENT, groups.get("*", []))


def robots_allows(rules: list[_Rule], path: str) -> bool:
    """Whether the rules leave `path` to the reader: the longest rule that matches
    decides, and `Allow` wins between two of one length."""
    decided: _Rule | None = None
    path = unquote(path)
    for rule in rules:
        if rule.matches(path) and (
            decided is None
            or rule.length > decided.length
            or (rule.length == decided.length and rule.allow)
        ):
            decided = rule
    return decided is None or decided.allow


class _Sitemap:
    """One sitemap file, parsed as its bytes arrive. `kind` is `urlset` or
    `sitemapindex`, '' for a file that is neither; `entries` are its `(loc, lastmod)`
    pairs; `whole` says that the file was read to its end and named an entry. A
    document type declaration or an entity declaration raises `protocol` at the
    declaration, before the parser reads what it declares."""

    def __init__(self, *, probe: bool = False) -> None:
        self.kind = ""
        self.entries: list[tuple[str, str]] = []
        self.whole = False
        # A probe stops at the root element: it asks only whether a sitemap answers.
        self._probe = probe
        self._depth = 0
        self._field = ""
        self._text: list[str] = []
        self._size = 0
        self._found = {"loc": "", "lastmod": ""}
        self._stopped = False
        parser = expat.ParserCreate(namespace_separator=" ")
        parser.buffer_text = True
        parser.StartDoctypeDeclHandler = self._refuse
        parser.EntityDeclHandler = self._refuse
        parser.UnparsedEntityDeclHandler = self._refuse
        parser.ExternalEntityRefHandler = self._refuse
        parser.StartElementHandler = self._start
        parser.EndElementHandler = self._end
        parser.CharacterDataHandler = self._data
        self._parser = parser

    @staticmethod
    def _refuse(*_: object) -> NoReturn:
        raise ReaderError("protocol")

    def _start(self, name: str, attributes: dict[str, str]) -> None:
        self._depth += 1
        local = name.rsplit(" ", 1)[-1]
        if self._depth == 1:
            self.kind = local if local in ("urlset", "sitemapindex") else ""
            self._stopped = self._probe or not self.kind
        elif self._depth == 3 and local in self._found:
            self._field, self._text, self._size = local, [], 0

    def _data(self, data: str) -> None:
        if self._field and self._size <= MAX_METADATA_BYTES:
            self._text.append(data)
            self._size += len(data)

    def _end(self, name: str) -> None:
        if self._depth == 3 and self._field:
            self._found[self._field] = "".join(self._text).strip()
            self._field = ""
        elif self._depth == 2:
            if self._found["loc"] and len(self.entries) < MAX_SITEMAP_ENTRIES:
                self.entries.append((self._found["loc"], self._found["lastmod"]))
            elif self._found["loc"]:
                # An entry past the bound: the file names more pages than are taken.
                self._stopped = True
            self._found = {"loc": "", "lastmod": ""}
        self._depth -= 1

    def feed(self, chunk: bytes) -> bool:
        """Parse the next bytes; False when the file needs no further byte."""
        try:
            self._parser.Parse(chunk, False)
        except expat.ExpatError:
            self._stopped = True
        return not self._stopped

    def finish(self, *, read: bool) -> None:
        """End the file. `read` says that every byte of a 200 answer was fed."""
        if not read or self._stopped:
            return
        try:
            self._parser.Parse(b"", True)
        except expat.ExpatError:
            return
        self.whole = bool(self.kind and self.entries)


def _encode(file: int, entry: int, listed: int) -> str:
    """The checkpoint before entry `entry` of sitemap file `file`, after `listed`
    pages: three numbers, no address and no text."""
    return json.dumps({"file": file, "entry": entry, "listed": listed}, separators=(",", ":"))


def _decode(checkpoint: str | None) -> tuple[int, int, int]:
    """A checkpoint's file, entry and listed count. One this reader did not write
    starts the listing over, which is always a listing it may make."""
    try:
        data = json.loads(checkpoint) if checkpoint and len(checkpoint) <= 256 else None
    except (ValueError, RecursionError):
        data = None
    if (
        not isinstance(data, dict)
        or set(data) != {"file", "entry", "listed"}
        or not all(type(value) is int and 0 <= value <= 10**9 for value in data.values())
    ):
        return 0, 0, 0
    return data["file"], data["entry"], data["listed"]


def _modified(lastmod: str) -> str:
    """A `<lastmod>` as a time with its offset; '' for one that is no date. A date and
    a time without an offset are read as UTC."""
    try:
        when = datetime.fromisoformat(lastmod)
    except ValueError:
        return ""
    return lastmod if when.tzinfo is not None else when.replace(tzinfo=UTC).isoformat()


def _path_tags(path: str, count: int) -> tuple[str, ...]:
    """`path:<segment>` for each of the first `count` segments of a page's path, as the
    URL writes them and in lower case, each tag once. A segment whose tag would be
    over the bound of a put is left out, and no later segment takes its place: one
    long name costs the page a tag, never its upload."""
    segments = [segment for segment in path.split("?", 1)[0].split("/") if segment][:count]
    tags = (f"path:{segment.lower()}" for segment in segments)
    return tuple(dict.fromkeys(tag for tag in tags if len(tag) <= MAX_TAG_CHARS))


def _media_type(headers: httpx.Headers) -> str:
    declared: str = headers.get("content-type", "")
    return declared.split(";", 1)[0].strip().lower()


def _charset(headers: httpx.Headers) -> str:
    """The codec of a page's declared character set, UTF-8 when it declares none."""
    for parameter in headers.get("content-type", "").split(";")[1:]:
        name, _, value = parameter.partition("=")
        if name.strip().lower() == "charset":
            codec = _CHARSETS.get(value.strip().strip("\"'").lower())
            if codec is None:
                raise ReaderError("protocol")
            return codec
    return "utf-8"


@dataclass(frozen=True, repr=False)
class _Answer:
    """One answer: its status and headers, and for a 200 the bytes read of its body.
    `cut` says that the body is longer than the bound it was read to."""

    status: int
    headers: httpx.Headers
    body: bytes = b""
    cut: bool = False

    def refuse(self) -> None:
        """Raise for an answer that ends the turn: the origin asks for a wait, or fails."""
        if self.status == 429 or (self.status == 503 and "retry-after" in self.headers):
            raise ReaderError("rate_limited")
        if self.status >= 500:
            raise ReaderError("upstream_unavailable")


class _Origin:
    """The requests of one turn: a GET of a path at the profile's origin, one at a
    time. The origin's name is resolved before the first, and each request goes to
    that address under the origin's name, so the certificate is verified for the name
    and a later answer of the name server changes nothing. A failure raises
    `ReaderError`."""

    def __init__(
        self,
        origin: str,
        transport: httpx.AsyncBaseTransport,
        resolve: Resolver,
        sleep: Callable[[float], Awaitable[None]],
        delay_s: float,
    ) -> None:
        self.origin = origin
        self._url = httpx.URL(origin)
        self._transport, self._resolve, self._sleep = transport, resolve, sleep
        self._delay_s = delay_s
        self._pinned: httpx.URL | None = None
        self._asked = False
        self._one = asyncio.Lock()

    def path_of(self, link: str) -> str | None:
        """The path and query of `link` when it is a page of this origin, else None."""
        link = link.strip()
        if not visible_ascii(link, MAX_METADATA_BYTES) or "\\" in link:
            return None
        try:
            url = httpx.URL(link)
        except httpx.InvalidURL:
            return None
        if (url.scheme, url.host, url.port, url.userinfo) != (
            "https",
            self._url.host,
            self._url.port,
            b"",
        ):
            return None
        path = url.raw_path.decode("ascii")
        return path if _is_path(path) else None

    async def get(
        self,
        path: str,
        *,
        limit: int,
        deadline: float,
        media_type: str = "",
        feed: Callable[[bytes], bool] | None = None,
    ) -> _Answer:
        """The answer to a GET of `path`. A 200 body is read up to `limit` bytes: into
        the answer, or into `feed` until it answers False. With `media_type`, a body
        of another type is not read. `deadline` is on the running loop's clock."""
        if not _is_path(path):
            raise ReaderError("protocol")
        try:
            async with asyncio.timeout_at(deadline), self._one:
                if self._asked:
                    await self._sleep(self._delay_s)
                self._asked = True
                return await self._send(path, limit, media_type, feed)
        except (TimeoutError, httpx.TimeoutException):
            raise ReaderError("timeout") from None
        except AddressResolutionError as error:
            code: Literal["timeout", "upstream_unavailable"] = (
                "timeout" if error.code == "timeout" else "upstream_unavailable"
            )
            raise ReaderError(code) from None
        except (httpx.HTTPError, OSError):
            raise ReaderError("upstream_unavailable") from None

    async def _pin(self) -> httpx.URL:
        """The origin at the one address this turn asks."""
        if self._pinned is None:
            address = await self._resolve(self._url.host)
            # A name with no address and a name with an address inside a private
            # network are both no origin to ask.
            if address is None or not _is_public(address):
                raise ReaderError("upstream_unavailable")
            self._pinned = self._url.copy_with(host=str(address))
        return self._pinned

    async def _send(
        self, path: str, limit: int, media_type: str, feed: Callable[[bytes], bool] | None
    ) -> _Answer:
        request = httpx.Request(
            "GET",
            (await self._pin()).copy_with(raw_path=path.encode("ascii")),
            headers={
                "host": self._url.netloc.decode("ascii"),
                "user-agent": AGENT,
                "accept": "text/html, application/xml, text/xml, text/plain",
                "accept-encoding": "identity",
            },
            extensions={
                "timeout": dict.fromkeys(("connect", "read", "write", "pool"), REQUEST_TIMEOUT_S),
                "sni_hostname": self._url.host,
            },
        )
        response = await self._transport.handle_async_request(request)
        try:
            headers = response.headers
            if response.status_code != 200 or (media_type and _media_type(headers) != media_type):
                return _Answer(response.status_code, headers)
            if headers.get("content-encoding", "identity").strip().lower() != "identity":
                raise ReaderError("protocol")
            if not isinstance(response.stream, httpx.AsyncByteStream):
                raise ReaderError("protocol")
            declared = headers.get("content-length", "")
            if feed is None and declared.isdecimal() and int(declared) > limit:
                return _Answer(200, headers, cut=True)
            body, read = bytearray(), 0
            async for chunk in response.stream:
                within = chunk[: limit - read]
                read += len(chunk)
                if feed is None:
                    body += within
                elif within and not feed(within):
                    break
                if read > limit:
                    return _Answer(200, headers, bytes(body), cut=True)
            return _Answer(200, headers, bytes(body))
        finally:
            await response.aclose()


class SitemapReader:
    """One turn of one sitemap source. What it listed and read is its evidence."""

    def __init__(
        self, config: _Config, origin: _Origin, *, files_per_call: int = FILES_PER_CALL
    ) -> None:
        self._config, self._origin, self._files_per_call = config, origin, files_per_call
        self._rules: list[_Rule] | None = None
        # The `<lastmod>` this reader's listing gave each page it named.
        self._listed: dict[str, str] = {}
        # Whether this reader's listing read the sitemap: without it a not-found
        # answer may be a lost origin.
        self._readable = False

    async def _robots(self, deadline: float) -> list[_Rule]:
        """The origin's rules for this reader, read once a turn. A `robots.txt` that
        is not found sets none; one that cannot be read ends the turn."""
        if self._rules is None:
            answer = await self._origin.get(
                "/robots.txt", limit=MAX_ROBOTS_BYTES, deadline=deadline
            )
            answer.refuse()
            rules: list[_Rule] = []
            if answer.status == 200:
                # `utf-8-sig` drops a byte order mark, which would hide the first line.
                rules = robots_rules(answer.body.decode("utf-8-sig", "replace"))
            if (
                answer.cut
                or len(rules) > MAX_ROBOTS_RULES
                or not (answer.status == 200 or 400 <= answer.status < 500)
            ):
                # Rules that were cut, are too many to apply or sit behind a redirect
                # are unknown, and so is what they disallow.
                raise ReaderError("protocol")
            self._rules = rules
        return self._rules

    def _admits(self, path: str, rules: list[_Rule]) -> bool:
        """Whether the profile and the origin's rules leave the page at `path` to
        this reader."""
        decoded = unquote(path)
        return (
            _is_path(path)
            and any(decoded.startswith(prefix) for prefix in self._config.include_prefixes)
            and not any(decoded.startswith(prefix) for prefix in self._config.exclude_prefixes)
            and robots_allows(rules, path)
        )

    async def _file(self, path: str, deadline: float, *, probe: bool = False) -> _Sitemap:
        """The sitemap file at `path`, which the origin's rules must leave to this
        reader as they must a page."""
        if not robots_allows(await self._robots(deadline), path):
            raise ReaderError("protocol")
        sitemap = _Sitemap(probe=probe)
        answer = await self._origin.get(
            path, limit=MAX_SITEMAP_BYTES, deadline=deadline, feed=sitemap.feed
        )
        answer.refuse()
        sitemap.finish(read=answer.status == 200 and not answer.cut)
        return sitemap

    async def _files(self, deadline: float) -> tuple[list[str | _Sitemap], bool]:
        """The sitemap's files in order, each by its path or as already read, and
        whether they are all of them: the file itself, or the files its index names.
        A file the index names on another origin, or one the origin's rules disallow,
        is not read."""
        root = await self._file(self._config.sitemap_path, deadline)
        if not root.kind:
            raise ReaderError("upstream_unavailable")
        self._readable = True
        if root.kind == "urlset":
            return [root], True
        rules = await self._robots(deadline)
        paths = [self._origin.path_of(loc) for loc, _ in root.entries]
        read: list[str | _Sitemap] = [
            path for path in paths if path is not None and robots_allows(rules, path)
        ]
        return read, root.whole and len(read) == len(paths)

    def _items(
        self, entries: list[tuple[str, str]], rules: list[_Rule], seen: set[str]
    ) -> list[Listed]:
        items = []
        for loc, lastmod in entries:
            path = self._origin.path_of(loc)
            if path is None or path in seen or not self._admits(path, rules):
                continue
            seen.add(path)
            modified = _modified(lastmod)
            # A `<lastmod>` that is no date is no revision: the page's text decides.
            self._listed[path] = lastmod if modified else ""
            items.append(Listed(path, self._listed[path], modified, "", self._origin.origin + path))
        return items

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]:
        """The sitemap's pages, a `Page` per PAGE_ITEMS entries and per file. Every
        call lists the whole sitemap, so `full` changes nothing; a call that goes on
        from a checkpoint names only the rest and is never complete."""
        first, entry, listed = _decode(checkpoint)
        resumed = bool(first or entry)
        rules = await self._robots(deadline)
        files, whole = await self._files(deadline)
        seen: set[str] = set()
        for index in range(first, min(len(files), first + self._files_per_call)):
            source = files[index]
            sitemap = source if isinstance(source, _Sitemap) else await self._file(source, deadline)
            # An index is followed one level: a file it names is a list of pages.
            entries = sitemap.entries if sitemap.kind == "urlset" else []
            whole = whole and sitemap.whole and sitemap.kind == "urlset"
            at = entry if index == first else 0
            while True:
                items = self._items(entries[at : at + PAGE_ITEMS], rules, seen)
                at += PAGE_ITEMS
                capped = listed + len(items) >= self._config.max_pages
                # A checkpoint's count may be above `max_pages`: that leaves room for
                # no page, and a negative bound would name all but the last few.
                items = items[: max(0, self._config.max_pages - listed)]
                listed += len(items)
                ended = at >= len(entries)
                if capped or (ended and index == len(files) - 1):
                    complete = whole and not resumed and not capped and listed > 0
                    yield Page(items, [], "", complete)
                    return
                following = _encode(index + 1, 0, listed) if ended else _encode(index, at, listed)
                yield Page(items, [], following, False, more=True)
                if ended:
                    break
        if first >= len(files):
            # The sitemap names fewer files than the checkpoint passed: nothing is left.
            yield Page([], [], "", False)

    async def _page(self, document_id: str, limit: int, deadline: float) -> _Answer:
        """The answer of the page `document_id`, which the profile and the origin's
        rules must leave to this reader."""
        if not self._admits(document_id, await self._robots(deadline)):
            raise ReaderError("protocol")
        answer = await self._origin.get(
            document_id, limit=limit, deadline=deadline, media_type="text/html"
        )
        # A 500 is the page's own failure: the origin answered, and the pages after
        # this one may be read. Any other answer that asks for a wait or reports an
        # outage ends the turn.
        if answer.status != 500:
            answer.refuse()
        return answer

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        answer = await self._page(document_id, self._config.max_page_bytes, deadline)
        if answer.cut:
            raise ReaderError("too_large")
        # A redirect, a not-found answer and a page that is not HTML are no document;
        # `removed` is the call that reports the page gone.
        if answer.status != 200 or _media_type(answer.headers) != "text/html":
            raise ReaderError("protocol")
        title, text = to_markdown(answer.body.decode(_charset(answer.headers), "replace"))
        lastmod = self._listed.get(document_id, "")
        return SyncDocument(
            id=document_id,
            title=title or document_id,
            text=text,
            link=self._origin.origin + document_id,
            revision=lastmod or hashlib.sha256(text.encode()).hexdigest(),
            modified_at=_modified(lastmod),
            tags=_path_tags(document_id, self._config.path_tag_segments),
            mime_type="text/markdown",
        )

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        """Whether the origin still has the page. `gone` needs its 404 or 410, a
        sitemap that this reader's listing read before it and a sitemap that answers
        again after it; every failure is `unknown`, and none is raised."""
        if not self._readable:
            return "unknown"
        try:
            answer = await self._page(document_id, 0, deadline)
            if answer.status == 200:
                return "present"
            if answer.status not in (404, 410):
                return "unknown"
            again = await self._file(self._config.sitemap_path, deadline, probe=True)
            return "gone" if again.kind else "unknown"
        except ReaderError:
            return "unknown"


class SitemapSite:
    """The reader class of a sitemap profile: `{"reader": "sitemap", "origin": ...}`
    and the keys of `_Config`. A profile without an https origin, with a credential
    file or with a key or value outside `_Config` raises `ValueError`.

    `transport`, `resolve` and `sleep` are what the requests are sent with, the name
    resolved with and the delay waited with; `files_per_call` is the sitemap files one
    call reads. The worker passes none, so every profile gets a transport that reads
    no proxy setting, the resolver that answers public addresses only, the loop's own
    sleep and FILES_PER_CALL; a test passes its own."""

    def __init__(
        self,
        profile: Profile,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolve: Resolver = resolve_public_address,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        files_per_call: int = FILES_PER_CALL,
    ) -> None:
        upstream = profile.upstream
        # The profile parser also admits http at a loopback address; this reader asks
        # https only.
        if upstream is None or upstream.sends_credential or not https_origin(upstream.origin):
            raise ValueError("a sitemap profile names an https origin and no credential file")
        self._config = _Config.model_validate_json(json.dumps(dict(profile.config)))
        paths = (
            self._config.sitemap_path,
            *self._config.include_prefixes,
            *self._config.exclude_prefixes,
        )
        if not all(map(_is_path, paths)):
            raise ValueError("a sitemap profile's paths start with one slash")
        self._origin = upstream.origin
        self._transport, self._resolve, self._sleep = transport, resolve, sleep
        # Whether the transport is this class's to build and to close.
        self._owns_transport = transport is None
        self._files_per_call = files_per_call

    async def aclose(self) -> None:
        """Close the transport this class built. One it was given stays open."""
        if self._owns_transport and self._transport is not None:
            transport, self._transport = self._transport, None
            await transport.aclose()

    def reader(self, binding: SyncBinding) -> SourceReader:
        if self._transport is None:
            # Built on the first turn: `--check` opens nothing.
            self._transport = httpx.AsyncHTTPTransport(retries=0, trust_env=False)
        origin = _Origin(
            self._origin,
            self._transport,
            self._resolve,
            self._sleep,
            self._config.delay_ms / 1000,
        )
        return SitemapReader(self._config, origin, files_per_call=self._files_per_call)
