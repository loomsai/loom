"""What every source reader keeps, whatever its protocol. A case is one reader kind over
a scripted upstream: the mapped reader, the sitemap reader and the table reader."""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom_source_worker.conformance.fake_upstream import (
    FAULT_KINDS,
    Fault,
    FaultKind,
    Faults,
    FaultyCaller,
    FaultyTransport,
    during,
)
from loom_source_worker.mapping import Mapping, definition_digest, digest, load
from loom_source_worker.readers.mcp_mapped import MappedReader
from loom_source_worker.sync_types import (
    Page,
    ReaderError,
    SourceReader,
    ToolDefinition,
    ToolResult,
)
from site_fakes import Site, index, profile, urlset
from site_fakes import page as html_page
from table_fakes import START_MS, Row, Table, secret
from table_fakes import profile as table_profile

_LIST = ToolDefinition("list", {"type": "object"}, {"type": "object"}, True)
_GET = ToolDefinition("get", {"type": "object"}, {"type": "object"}, True)
_NOT_FOUND = ToolResult(None, ["not_found: nothing has this id"], True)


def _soon() -> float:
    return asyncio.get_running_loop().time() + 30


class _Upstream:
    """A scripted server: five pages listed two at a time, and one tool that reads a page."""

    def __init__(self) -> None:
        self.documents = {f"page-{n}": f"The whole text of page {n}." for n in range(1, 6)}
        # A page's modified time, where it is not the scripted one.
        self.edited: dict[str, str] = {}
        self.readable = True
        self.cursor_prefix = ""
        self.echo: str | None = None
        self.url = "https://docs.example.test/"

    async def list_tools(self) -> list[ToolDefinition]:
        return [_LIST, _GET]

    async def call_tool(
        self, name: str, arguments: dict[str, Any], *, deadline: float
    ) -> ToolResult:
        if not self.readable:
            # A server that answers for what the connection cannot see as for what is not there.
            return _NOT_FOUND
        if name == "get":
            return self._get(arguments["id"])
        ids = sorted(self.documents)
        start = int(arguments.get("after", "0").removeprefix(self.cursor_prefix))
        more = start + 2 < len(ids)
        # Newest first: page-1 was edited last.
        items = [
            {
                "id": key,
                "title": "Title of " + key,
                "edited": self.edited.get(key, f"2026-01-0{6 - int(key[-1])}T00:00:00Z"),
            }
            for key in ids[start : start + 2]
        ]
        value = {"items": items, "next": self.cursor_prefix + str(start + 2) if more else None}
        return ToolResult(value, [json.dumps(value)], False)

    def _get(self, key: str) -> ToolResult:
        if key not in self.documents:
            return _NOT_FOUND
        value = {
            "id": self.echo or key,
            "title": "Title of " + key,
            "body": self.documents[key],
            "url": self.url + key,
        }
        return ToolResult(value, [], False)


def _raw() -> dict[str, Any]:
    return {
        "version": 1,
        "link_origins": ["https://docs.example.test"],
        "limits": {"max_result_bytes": 100_000, "max_text_bytes": 10_000, "max_pages_per_turn": 8},
        "fetch": {
            "tool": "get",
            "definition_sha256": definition_digest(_GET),
            "arguments": {"id": {"$value": "document_id"}},
            "result": "structured",
            "id_path": ["id"],
            "title_path": ["title"],
            "text_path": ["body"],
            "link_path": ["url"],
        },
        "list": {
            "tool": "list",
            "definition_sha256": definition_digest(_LIST),
            "arguments": {"space": {"$value": "scope"}, "after": {"$value": "cursor"}},
            "result": "structured",
            "items_path": ["items"],
            "id_path": ["id"],
            "modified_path": ["edited"],
            "title_path": ["title"],
            "next_cursor_path": ["next"],
            "complete": True,
            "changed_since": False,
        },
        "removed": {
            "mode": "fetch_not_found",
            "not_found": {"is_error": True, "text_prefix": "not_found"},
        },
    }


def _mapping(raw: dict[str, Any] | None = None) -> Mapping:
    return load(json.dumps(raw or _raw()).encode())


class _MappedCase:
    """The mapped reader over the scripted server."""

    missing, present = "page-9", "page-1"

    def __init__(self) -> None:
        self.upstream = _Upstream()
        self.texts = [*self.upstream.documents.values(), "Title of page-1"]

    def reader(self) -> SourceReader:
        return MappedReader(_mapping(), self.upstream, items=[], scope="space")

    def faulty_reader(self, faults: Faults) -> SourceReader:
        caller = FaultyCaller(self.upstream, faults)
        return MappedReader(_mapping(), caller, items=[], scope="space")

    def bounded_reader(self) -> SourceReader:
        """A reader whose call stops after two of the listing's three pages."""
        bounded = _raw()
        bounded["limits"]["max_pages_per_turn"] = 2
        return MappedReader(_mapping(bounded), self.upstream, items=[], scope="space")

    def partial_readers(self) -> list[SourceReader]:
        """Each way this reader's listing falls short of naming every document."""
        undeclared, selected = _raw(), _raw()
        undeclared["list"]["complete"] = False
        del selected["list"]
        return [
            self.bounded_reader(),
            MappedReader(_mapping(undeclared), self.upstream, items=[], scope="space"),
            MappedReader(_mapping(selected), self.upstream, items=["page-1", "page-2"], scope=""),
            MappedReader(_mapping(selected), self.upstream, items=[], scope=""),
        ]

    def remove_missing(self) -> None:
        """The server never had `missing`."""

    def lose_scope(self) -> None:
        self.upstream.readable = False


class _SitemapCase:
    """The sitemap reader over a scripted origin: five pages, which a sitemap index
    names in three files of two, two and one."""

    missing, present = "/guide/page-9", "/guide/page-1"

    def __init__(self) -> None:
        self.texts = [f"The whole text of page {n}." for n in range(1, 6)] + ["Title of page-1"]
        self.site = Site(self._files())

    def _files(self) -> dict[str, bytes]:
        paths = [f"/guide/page-{n}" for n in range(1, 6)]
        files = {
            path: html_page("Title of " + path.rsplit("/", 1)[-1], f"<p>{text}</p>")
            for path, text in zip(paths, self.texts, strict=False)
        }
        files["/sitemap.xml"] = index("/sitemaps/1.xml", "/sitemaps/2.xml", "/sitemaps/3.xml")
        for number, start in ((1, 0), (2, 2), (3, 4)):
            files[f"/sitemaps/{number}.xml"] = urlset(*paths[start : start + 2])
        return files

    def reader(self) -> SourceReader:
        return self.site.reader()

    def faulty_reader(self, faults: Faults) -> SourceReader:
        return self.site.reader(transport=FaultyTransport(self.site, faults))

    def bounded_reader(self) -> SourceReader:
        """A reader whose call stops after two of the sitemap's three files."""
        return self.site.reader(files_per_call=2)

    def partial_readers(self) -> list[SourceReader]:
        """Each way this reader's listing falls short of naming every page."""
        missing, ended_early, elsewhere = (Site(self._files()) for _ in range(3))
        del missing.files["/sitemaps/2.xml"]
        ended_early.files["/sitemaps/3.xml"] = ended_early.files["/sitemaps/3.xml"][:-20]
        elsewhere.files["/sitemap.xml"] = index(
            "/sitemaps/1.xml", "https://other.example.com/sitemaps/2.xml"
        )
        return [
            self.bounded_reader(),
            self.site.reader(profile(max_pages=5)),
            missing.reader(),
            ended_early.reader(),
            elsewhere.reader(),
        ]

    def remove_missing(self) -> None:
        """The origin never had `missing`."""

    def lose_scope(self) -> None:
        self.site.lost = True


class _TableCase:
    """The table reader over a scripted ClickHouse: five rows, listed two a page."""

    missing, present = "page-9", "page-1"

    def __init__(self, directory: Path) -> None:
        self.texts = [f"The whole text of page {n}." for n in range(1, 6)] + ["Title of page-1"]
        self.table = Table(
            [
                Row(f"page-{n}", START_MS + n * 1000, body=text, title=f"Title of page-{n}")
                for n, text in enumerate(self.texts[:5], start=1)
            ]
        )
        password = secret(directory / "password", "a-password")
        self.profile = table_profile(password, "deleted", page_rows=2)

    def reader(self) -> SourceReader:
        return self.table.reader(self.profile)

    def faulty_reader(self, faults: Faults) -> SourceReader:
        return self.table.reader(self.profile, transport=FaultyTransport(self.table, faults))

    def bounded_reader(self) -> SourceReader:
        """A reader whose call stops after two of the listing's three pages."""
        return self.table.reader(self.profile, pages_per_call=2)

    def partial_readers(self) -> list[SourceReader]:
        """The one way this reader's listing falls short of naming every row."""
        return [self.bounded_reader()]

    def remove_missing(self) -> None:
        """A row is gone only when the table says so: it marks `missing` deleted."""
        self.table.rows.append(Row(self.missing, START_MS + 9000, deleted=1))

    def lose_scope(self) -> None:
        self.table.down = True


@pytest.fixture(params=[_MappedCase, _SitemapCase, _TableCase])
def case(request: pytest.FixtureRequest, tmp_path: Path) -> Any:
    return request.param(tmp_path) if request.param is _TableCase else request.param()


async def _pages(
    reader: SourceReader, checkpoint: str | None = None, *, full: bool = True
) -> list[Page]:
    return [page async for page in reader.list_since(checkpoint, full=full, deadline=_soon())]


async def test_gone_needs_the_scope_to_stay_readable(case: Any) -> None:
    reader = case.reader()
    await _pages(reader)
    case.remove_missing()
    assert await reader.removed(case.missing, deadline=_soon()) == "gone"
    assert await reader.removed(case.present, deadline=_soon()) == "present"
    # A reader that has read nothing from its scope has no evidence for a removal.
    assert await case.reader().removed(case.missing, deadline=_soon()) == "unknown"

    case.lose_scope()
    # Nor does a scope that answered this reader before it was lost.
    assert await reader.removed(case.missing, deadline=_soon()) == "unknown"
    assert await reader.removed(case.present, deadline=_soon()) == "unknown"
    lost = case.reader()
    with pytest.raises(ReaderError):
        await _pages(lost)
    assert await lost.removed(case.missing, deadline=_soon()) == "unknown"
    assert await lost.removed(case.present, deadline=_soon()) == "unknown"


async def test_a_reader_without_a_complete_listing_never_reports_absence(case: Any) -> None:
    pages = await _pages(case.reader())
    assert [page.complete for page in pages] == [False, False, True]
    assert [page.more for page in pages] == [True, True, False]
    assert [page.gone for page in pages] == [[], [], []]
    for reader in case.partial_readers():
        partial = await _pages(reader)
        assert partial and not any(page.complete or page.gone for page in partial)
        # Nor does the call that goes on from where that one stopped: a listing that
        # resumes names only the rest of it.
        rest = await _pages(reader, partial[-1].checkpoint)
        assert rest and not any(page.complete or page.gone for page in rest)


async def test_a_call_that_stops_before_the_listings_end_says_more_is_left(case: Any) -> None:
    first = await _pages(case.bounded_reader())
    assert [page.more for page in first] == [True, True]
    rest = await _pages(case.bounded_reader(), first[-1].checkpoint)
    assert [page.more for page in rest] == [False]


async def test_a_checkpoint_holds_no_document_text(case: Any) -> None:
    pages = await _pages(case.reader())
    for reader in case.partial_readers():
        pages += await _pages(reader)
    for page in pages:
        assert len(page.checkpoint.encode()) <= 4096
        assert not any(text in page.checkpoint for text in case.texts)


@pytest.mark.parametrize("kind", FAULT_KINDS)
async def test_a_transient_error_is_never_gone(case: Any, kind: FaultKind) -> None:
    """Fails when a 5xx, a 429, a timeout or a refusal reads as a removal: a lookup of a
    present document under the fault answers anything but `gone`, and a listing whose
    second call fails reports nothing gone and ends on no complete page."""
    reader = case.faulty_reader(Faults((Fault(kind, "lookup", nth=-1),)))
    await _pages(reader)
    with during("lookup"):
        try:
            answer = await reader.removed(case.present, deadline=_soon())
        except ReaderError as e:
            # The upstream's rate limit may end the turn; it is no removal either.
            answer = f"raised:{e.code}"
    assert answer != "gone"

    pages: list[Page] = []
    listing = case.faulty_reader(Faults((Fault(kind, "listing", nth=1),)))
    with during("listing"), contextlib.suppress(ReaderError):
        async for page in listing.list_since(None, full=True, deadline=_soon()):
            pages.append(page)
    assert not any(page.complete or page.gone for page in pages)


@pytest.mark.parametrize(
    ("url", "body"),
    [
        ("https://api.example.com/files/doc-0002/permissions", b""),
        ("https://api.example.com/files?id=doc-0002", b""),
        ("https://api.example.com/graphql", b'{"variables":{"id":"doc-0002"}}'),
    ],
)
async def test_a_targeted_fault_fails_the_calls_naming_its_id_alone(url: str, body: bytes) -> None:
    """Fails when a fault aimed at one id misses a call that names it in a path segment, a
    query value or the body, as a lookup by a resource's address does, or fails a call
    for another id."""
    inner = httpx.MockTransport(lambda request: httpx.Response(200, json={}))
    transport = FaultyTransport(
        inner, Faults((Fault("server_error", "lookup", target="doc-0002"),))
    )
    async with httpx.AsyncClient(transport=transport) as client:
        with during("lookup"):
            named = await client.post(url, content=body)
            other = await client.post(
                url.replace("doc-0002", "doc-0003"), content=body.replace(b"doc-0002", b"doc-0003")
            )
    assert (named.status_code, other.status_code) == (503, 200)


def _reordered(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _reordered(value[key]) for key in reversed(value)}
    return [_reordered(item) for item in value] if isinstance(value, list) else value


def test_mapping_digest_is_canonical() -> None:
    raw = _raw()
    compact = json.dumps(raw, separators=(",", ":")).encode()
    spread = json.dumps(_reordered(raw), indent=3).encode()
    assert compact != spread
    assert digest(load(compact)) == digest(load(spread))
    # A key written as null is the key left out.
    raw["fetch"]["revision_path"] = None
    assert digest(load(json.dumps(raw).encode())) == digest(load(compact))
    raw["limits"]["max_pages_per_turn"] += 1
    assert digest(load(json.dumps(raw).encode())) != digest(load(compact))


async def test_a_cursor_too_long_for_the_checkpoint_is_refused() -> None:
    upstream = _Upstream()
    upstream.cursor_prefix = "c" * 5000
    reader = MappedReader(_mapping(), upstream, items=[], scope="space")
    with pytest.raises(ReaderError) as refused:
        await _pages(reader)
    assert refused.value.code == "protocol"


def _by_time(pages_per_turn: int) -> dict[str, Any]:
    """The scripted mapping with a listing that can filter by time."""
    raw = _raw()
    raw["limits"]["max_pages_per_turn"] = pages_per_turn
    raw["list"]["changed_since"] = True
    raw["list"]["arguments"]["edited_after"] = {"$value": "since"}
    return raw


async def test_a_listing_resumes_from_its_checkpoint_and_then_filters_by_time() -> None:
    raw = _by_time(2)
    seen: list[dict[str, Any]] = []

    class _Recording(_Upstream):
        async def call_tool(
            self, name: str, arguments: dict[str, Any], *, deadline: float
        ) -> ToolResult:
            seen.append(arguments)
            return await super().call_tool(name, arguments, deadline=deadline)

    upstream = _Recording()
    first = await _pages(MappedReader(_mapping(raw), upstream, items=[], scope="space"))
    rest = await _pages(
        MappedReader(_mapping(raw), upstream, items=[], scope="space"), first[-1].checkpoint
    )
    # The second call ends the listing, and has named only its last page.
    assert [len(first), len(rest)] == [2, 1]
    assert (rest[-1].more, rest[-1].complete) == (False, False)
    # The newest time, listed in the first turn, is carried to the end of the listing,
    # and the next listing trails it by 60 s.
    assert json.loads(rest[-1].checkpoint)["since"] == "2026-01-04T23:59:00Z"
    changed = await _pages(
        MappedReader(_mapping(raw), upstream, items=[], scope="space"),
        rest[-1].checkpoint,
        full=False,
    )
    assert seen == [
        {"space": "space"},
        {"space": "space", "after": "2"},
        {"space": "space", "after": "4"},
        {"space": "space", "edited_after": "2026-01-04T23:59:00Z"},
        {"space": "space", "edited_after": "2026-01-04T23:59:00Z", "after": "2"},
    ]
    # A full listing asked for while a filtered one is unfinished starts again, unfiltered.
    del seen[:]
    await _pages(
        MappedReader(_mapping(raw), upstream, items=[], scope="space"), changed[-1].checkpoint
    )
    assert seen == [{"space": "space"}, {"space": "space", "after": "2"}]


async def test_an_edit_made_while_a_listing_runs_is_inside_the_next_listing_by_time() -> None:
    upstream, clock = _Upstream(), [datetime(2026, 1, 6, 12, 0, tzinfo=UTC)]

    def reader() -> MappedReader:
        return MappedReader(
            _mapping(_by_time(2)), upstream, items=[], scope="space", now=lambda: clock[0]
        )

    first = await _pages(reader())
    # Before the listing's second turn, a page it has listed and one it has not are edited.
    clock[0] += timedelta(minutes=5)
    upstream.edited = {"page-1": "2026-01-06T12:00:10Z", "page-5": "2026-01-06T12:03:20Z"}
    rest = await _pages(reader(), first[-1].checkpoint)
    assert not rest[-1].more
    # The next listing starts a minute before this one began, so it names page-1's edit.
    assert json.loads(rest[-1].checkpoint)["since"] == "2026-01-06T11:59:00Z"


async def test_a_time_in_the_future_never_moves_the_next_listing_past_the_clock() -> None:
    upstream, clock = _Upstream(), [datetime(2026, 1, 6, 12, 0, tzinfo=UTC)]
    upstream.edited = {"page-3": "2031-01-01T00:00:00Z"}

    def reader() -> MappedReader:
        return MappedReader(
            _mapping(_by_time(8)), upstream, items=[], scope="space", now=lambda: clock[0]
        )

    *_, last = await _pages(reader())
    assert json.loads(last.checkpoint)["since"] == "2026-01-06T11:59:00Z"
    # Each listing by time names that page again, and still starts a minute before itself.
    clock[0] += timedelta(hours=1)
    *_, last = await _pages(reader(), last.checkpoint, full=False)
    assert json.loads(last.checkpoint)["since"] == "2026-01-06T12:59:00Z"


async def test_a_selected_source_reports_gone_only_while_its_last_read_document_reads() -> None:
    raw = _raw()
    del raw["list"]
    upstream = _Upstream()
    reader = MappedReader(_mapping(raw), upstream, items=["page-1", "page-2", "page-9"], scope="")
    await reader.fetch("page-1", deadline=_soon())
    assert await reader.removed("page-9", deadline=_soon()) == "gone"
    # The one document this reader read is removed: nothing shows the scope still answers.
    del upstream.documents["page-1"]
    assert await reader.removed("page-1", deadline=_soon()) == "unknown"
    assert await reader.removed("page-9", deadline=_soon()) == "unknown"
    assert await reader.removed("page-2", deadline=_soon()) == "present"
    assert await reader.removed("page-9", deadline=_soon()) == "gone"
    upstream.readable = False
    assert await reader.removed("page-9", deadline=_soon()) == "unknown"

    # The document read last is the one asked about: page-2, which this reader read
    # before it and which still reads, is not tried.
    upstream.readable = True
    await reader.fetch("page-2", deadline=_soon())
    await reader.fetch("page-3", deadline=_soon())
    del upstream.documents["page-3"]
    assert await reader.removed("page-3", deadline=_soon()) == "unknown"


async def test_a_fetched_document_echoes_the_requested_id_and_keeps_only_an_approved_link() -> None:
    upstream = _Upstream()
    reader = MappedReader(_mapping(), upstream, items=[], scope="space")
    document = await reader.fetch("page-1", deadline=_soon())
    assert (document.id, document.title) == ("page-1", "Title of page-1")
    assert document.text == upstream.documents["page-1"]
    assert document.link == "https://docs.example.test/page-1"

    for url in ("http://docs.example.test/", "https://docs.example.test.other.test/"):
        upstream.url = url
        assert (await reader.fetch("page-1", deadline=_soon())).link == ""

    upstream.echo = "page-2"
    with pytest.raises(ReaderError) as refused:
        await reader.fetch("page-1", deadline=_soon())
    assert refused.value.code == "protocol"
