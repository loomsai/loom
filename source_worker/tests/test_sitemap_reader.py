"""The sitemap reader over a scripted origin: its network rules, its listing, its fetch
and its removal check, alone and through the sync engine. No test sends a request."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import ipaddress
import json
import logging
import os
import sys
from collections.abc import AsyncIterator
from functools import partial
from pathlib import Path
from typing import Any

import httpx
import pytest
from loom_source_worker import service_backend, sync_main
from loom_source_worker.budget import observation
from loom_source_worker.readers import sitemap
from loom_source_worker.readers.sitemap import AGENT, SitemapSite, robots_allows, robots_rules
from loom_source_worker.service_backend import Profile, ServiceBackend, parse_profile
from loom_source_worker.sync import SyncLimits, TurnReport, run_turn
from loom_source_worker.sync_types import (
    FollowsMoves,
    Page,
    ReaderError,
    ReportsOptions,
    SourceReader,
)
from site_fakes import BINDING, ORIGIN, PIN, Site, index, page, profile, urlset
from turn_fakes import Loom

_HTML = {"content-type": "text/html; charset=utf-8"}


def _soon() -> float:
    return asyncio.get_running_loop().time() + 30


async def _pages(reader: SourceReader, checkpoint: str | None = None) -> list[Page]:
    return [page async for page in reader.list_since(checkpoint, full=True, deadline=_soon())]


def _ids(pages: list[Page]) -> list[str]:
    return [item.id for listed in pages for item in listed.items]


def _text(number: int) -> bytes:
    return page(f"Page {number}", f"<h1>Page {number}</h1><p>The whole text of page {number}.</p>")


def _guide(count: int = 3) -> Site:
    """An origin of `count` pages, all in one sitemap with one `<lastmod>`."""
    files = {f"/guide/page-{number}": _text(number) for number in range(1, count + 1)}
    return Site({**files, "/sitemap.xml": urlset(*((path, "2026-01-05") for path in files))})


def _streamed(pieces: list[bytes], headers: dict[str, str]) -> tuple[httpx.Response, list[int]]:
    """A 200 answer sent a piece at a time, and the numbers of the pieces that were read."""
    read: list[int] = []

    async def body() -> AsyncIterator[bytes]:
        for number, piece in enumerate(pieces):
            read.append(number)
            yield piece

    return httpx.Response(200, content=body(), headers=headers), read


def _paragraphs(count: int) -> list[bytes]:
    """`count` pieces of a page, 1,000 bytes each."""
    return [b"<p>" + b"x" * 993 + b"</p>"] * count


class _Held(Loom):
    """`Loom` that keeps what a turn sent it: each copy's revision, the checkpoint and
    the copies a commit retired."""

    def __init__(self) -> None:
        super().__init__(reader="sitemap", due=10**6)
        self.copies: dict[str, str] = {}
        self.checkpoint = ""
        self.retired: list[str] = []

    async def claim(self, readers: list[str], digests: list[str]) -> dict[str, Any]:
        answer = await super().claim(readers, digests)
        answer["source"]["checkpoint"] = self.checkpoint
        return answer

    async def stored(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self._record("stored", arguments)
        items = [
            {"document_id": held, "revision": revision, "searchable": True}
            for held, revision in sorted(self.copies.items())
        ]
        return {"items": items, "next": ""}

    async def put(self, arguments: dict[str, Any]) -> dict[str, Any]:
        answer = await super().put(arguments)
        self.copies[arguments["document_id"]] = arguments["revision"]
        return answer

    async def commit(self, arguments: dict[str, Any]) -> dict[str, Any]:
        self._record("commit", arguments)
        self.checkpoint = arguments["checkpoint"]
        gone = [seen["document_id"] for seen in arguments["observations"]]
        self.retired += [held for held in gone if self.copies.pop(held, None) is not None]
        return {"status": "ok", "next_due_s": 900, "source_id": "source-1", "retired": len(gone)}


async def _turn(loom: _Held, site: Site, held: Profile | None = None, **limits: int) -> TurnReport:
    """One turn of the engine over the reader class the backend builds for `held`."""
    held = held or profile()
    backend = ServiceBackend(
        [held],
        {"sitemap": partial(SitemapSite, transport=site, resolve=site.resolve, sleep=site.sleep)},
    )
    loom.digest = held.digest
    return await run_turn(
        loom,
        backend,
        readers=backend.readers,
        digests=backend.digests,
        limits=SyncLimits(**limits),
        now=asyncio.get_running_loop().time,
    )


async def test_only_the_profiles_origin_is_fetched() -> None:
    """Fails when a `<loc>` on another host, scheme or port is listed or requested,
    when a redirect is followed, when a request goes anywhere but the one address the
    origin's name resolved to, or when an origin at a private address is asked."""
    site = _guide(1)
    site.files["/sitemap.xml"] = urlset(
        "/guide/page-1",
        "/guide/moved",
        "https://other.example.com/guide/elsewhere",
        "http://docs.example.com/guide/plain",
        "https://docs.example.com:8443/guide/port",
        "https://reader@docs.example.com/guide/named",
        "https://docs.example.com.other.example.com/guide/suffix",
        "//other.example.com/guide/relative",
        "https://docs.example.com/guide/../private/page",
        "https://docs.example.com//other.example.com/guide/",
    )
    away = {"location": "https://other.example.com/guide/moved"}
    site.answers["/guide/moved"] = [httpx.Response(302, headers=away) for _ in range(2)]
    reader = site.reader(profile(include_prefixes=["/guide/"]))

    assert _ids(await _pages(reader)) == ["/guide/page-1", "/guide/moved"]
    assert (await reader.fetch("/guide/page-1", deadline=_soon())).link == ORIGIN + "/guide/page-1"
    with pytest.raises(ReaderError, match="^protocol$"):
        await reader.fetch("/guide/moved", deadline=_soon())
    assert await reader.removed("/guide/moved", deadline=_soon()) == "unknown"
    # An id that is no path of the origin under the profile's prefix sends no request.
    asked = len(site.requests)
    for outside in (
        "//other.example.com/guide/",
        "https://other.example.com/guide/",
        "guide/page-1",
        "/private/page",
        "/guide/../private/page",
        "/guide/%2e%2e/private/page",
        "/guide/..%2fprivate/page",
        "/guide\\..\\private",
        "/guide/page-1#top",
    ):
        with pytest.raises(ReaderError, match="^protocol$"):
            await reader.fetch(outside, deadline=_soon())
        assert await reader.removed(outside, deadline=_soon()) == "unknown"
    assert len(site.requests) == asked

    assert site.paths() == [
        "/robots.txt",
        "/sitemap.xml",
        "/guide/page-1",
        "/guide/moved",
        "/guide/moved",
    ]
    for request in site.requests:
        url = request.url
        assert (url.scheme, url.host, url.port) == ("https", str(PIN), None)
        assert request.headers["host"] == "docs.example.com"
        assert request.extensions["sni_hostname"] == "docs.example.com"
    # The name is resolved once, and every request of the turn goes to that address.
    assert site.resolved == ["docs.example.com"]

    async def private(host: str) -> ipaddress.IPv4Address:
        return ipaddress.IPv4Address("10.0.0.5")

    for held, options in (
        (profile(), {"resolve": private}),
        # The worker's own resolver, which looks up no name for an origin written as
        # an address.
        (profile(origin="https://10.0.0.5"), {}),
        (profile(origin="https://169.254.169.254"), {}),
        (profile(origin="https://[::1]"), {}),
    ):
        inside = _guide(1)
        unreachable = SitemapSite(held, transport=inside, sleep=inside.sleep, **options)
        reader = unreachable.reader(BINDING)
        with pytest.raises(ReaderError, match="^upstream_unavailable$"):
            await _pages(reader)
        with pytest.raises(ReaderError, match="^upstream_unavailable$"):
            await reader.fetch("/guide/page-1", deadline=_soon())
        assert inside.requests == []


_DECLARED = (
    # An internal entity that would name a page.
    '<!DOCTYPE urlset [<!ENTITY page "https://docs.example.com/guide/page-1">]>'
    "<urlset><url><loc>&page;</loc></url></urlset>",
    # An external entity.
    '<!DOCTYPE urlset [<!ENTITY page SYSTEM "file:///etc/hostname">]>'
    "<urlset><url><loc>https://docs.example.com/guide/&page;</loc></url></urlset>",
    # Entities that expand into each other.
    '<!DOCTYPE urlset [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;&a;&a;&a;&a;">'
    '<!ENTITY c "&b;&b;&b;&b;&b;&b;&b;&b;">]>'
    "<urlset><url><loc>https://docs.example.com/guide/&c;</loc></url></urlset>",
    # A declaration that only names an external subset.
    '<!DOCTYPE urlset SYSTEM "https://other.example.com/sitemap.dtd">'
    "<urlset><url><loc>https://docs.example.com/guide/page-1</loc></url></urlset>",
)


@pytest.mark.parametrize("encoding", ["utf-8", "utf-16"])
@pytest.mark.parametrize("document", _DECLARED)
async def test_the_xml_parser_refuses_a_doctype_and_entities(document: str, encoding: str) -> None:
    """Fails when a sitemap with a document type declaration lists a page, expands an
    entity or reads past the declaration, in the sitemap file or in a file its index
    names, in either encoding the parser detects."""
    declared = ('<?xml version="1.0"?>' + document).encode(encoding)
    parser = sitemap._Sitemap()
    with pytest.raises(ReaderError, match="^protocol$"):
        parser.feed(declared)
    # The refusal came at the declaration: the root element was never reached.
    assert (parser.kind, parser.entries, parser.whole) == ("", [], False)

    site = _guide(1)
    site.files["/sitemap.xml"] = declared
    with pytest.raises(ReaderError, match="^protocol$"):
        await _pages(site.reader())
    assert site.paths() == ["/robots.txt", "/sitemap.xml"]

    site.files |= {"/sitemap.xml": index("/pages.xml"), "/pages.xml": declared}
    with pytest.raises(ReaderError, match="^protocol$"):
        await _pages(site.reader())

    # The five entities XML itself defines are text, and need no declaration.
    site.files["/pages.xml"] = urlset("/guide/page-1?part=1&amp;view=full")
    assert _ids(await _pages(site.reader())) == ["/guide/page-1?part=1&view=full"]


async def test_an_index_is_followed_one_level_and_no_further() -> None:
    """Fails when a file that an index names is read as an index, when a file on
    another origin is requested, or when a listing that left files unread is complete."""
    site = _guide(3)
    site.files |= {
        "/sitemap.xml": index(
            "/sitemaps/pages.xml",
            "/sitemaps/more.xml",
            "https://other.example.com/sitemap.xml",
        ),
        "/sitemaps/pages.xml": urlset("/guide/page-1", "/guide/page-2"),
        "/sitemaps/more.xml": index("/sitemaps/deep.xml"),
        "/sitemaps/deep.xml": urlset("/guide/page-3"),
    }

    pages = await _pages(site.reader())

    assert _ids(pages) == ["/guide/page-1", "/guide/page-2"]
    assert site.paths() == [
        "/robots.txt",
        "/sitemap.xml",
        "/sitemaps/pages.xml",
        "/sitemaps/more.xml",
    ]
    assert not any(listed.complete or listed.gone for listed in pages)

    # An index whose files are all lists of pages on the origin is read whole.
    site.files["/sitemap.xml"] = index("/sitemaps/pages.xml", "/sitemaps/deep.xml")
    whole = await _pages(site.reader())
    assert _ids(whole) == ["/guide/page-1", "/guide/page-2", "/guide/page-3"]
    assert [(listed.complete, listed.more) for listed in whole] == [(False, True), (True, False)]


async def test_a_cut_or_empty_sitemap_is_never_complete(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a listing is complete though a sitemap file answered an error, ended
    before its last tag, was cut at the reader's bound, held no page or reached
    `max_pages`, or when a copy is retired on such a listing."""
    assert [listed.complete for listed in await _pages(_guide(3).reader())] == [True]

    ended_early, empty, missing, bounded, many = (_guide(3) for _ in range(5))
    ended_early.files["/sitemap.xml"] = ended_early.files["/sitemap.xml"][:-30]
    empty.files["/sitemap.xml"] = urlset()
    missing.files |= {
        "/sitemap.xml": index("/pages.xml", "/absent.xml"),
        "/pages.xml": urlset("/guide/page-1", "/guide/page-2", "/guide/page-3"),
    }
    for cut, capped, expected in (
        (ended_early, profile(), ["/guide/page-1", "/guide/page-2"]),
        (empty, profile(), []),
        (missing, profile(), ["/guide/page-1", "/guide/page-2", "/guide/page-3"]),
        (many, profile(max_pages=3), ["/guide/page-1", "/guide/page-2", "/guide/page-3"]),
        (many, profile(max_pages=2), ["/guide/page-1", "/guide/page-2"]),
    ):
        pages = await _pages(cut.reader(capped))
        assert _ids(pages) == expected
        assert pages and not any(listed.complete or listed.gone for listed in pages)

    # A file longer than the reader's bound is cut there, not read to its end: the
    # pages before the cut are listed.
    entries = [f"<url><loc>{ORIGIN}/guide/page-{n}</loc></url>".encode() for n in range(1000)]
    answer, read = _streamed([b"<urlset>", *entries], {"content-type": "application/xml"})
    bounded.answers["/sitemap.xml"] = [answer]
    monkeypatch.setattr(sitemap, "MAX_SITEMAP_BYTES", 1_000)
    pages = await _pages(bounded.reader())
    assert len(_ids(pages)) == 16 and len(read) == 18
    assert not any(listed.complete for listed in pages)
    whole = urlset(*(f"/guide/page-{number}" for number in range(1, 4)))
    monkeypatch.setattr(sitemap, "MAX_SITEMAP_BYTES", len(whole) - 1)
    many.files["/sitemap.xml"] = whole
    assert not any(listed.complete for listed in await _pages(many.reader()))
    monkeypatch.setattr(sitemap, "MAX_SITEMAP_BYTES", len(whole))
    monkeypatch.setattr(sitemap, "MAX_SITEMAP_ENTRIES", 2)
    pages = await _pages(many.reader())
    assert len(_ids(pages)) == 2 and not any(listed.complete for listed in pages)
    monkeypatch.setattr(sitemap, "MAX_SITEMAP_ENTRIES", 3)
    assert [listed.complete for listed in await _pages(many.reader())] == [True]

    # Through the engine: a copy of a page the listing does not name stays, until a
    # listing that was read whole does not name it either.
    loom = _Held()
    loom.copies["/guide/old"] = "2025-12-01"
    for cut in (ended_early, empty, missing):
        report = await _turn(loom, cut)
        assert (report.error, report.retired, loom.retired) == ("", 0, [])
    assert (await _turn(loom, many, profile(max_pages=3))).retired == 0
    report = await _turn(loom, many)
    assert (report.listing, report.retired, loom.retired) == ("complete", 1, ["/guide/old"])


@pytest.mark.parametrize("count", [40, 45, 139, 10**9])
@pytest.mark.parametrize("entry", [0, 100])
async def test_a_checkpoint_at_or_past_max_pages_lists_nothing(entry: int, count: int) -> None:
    """Fails when a call that starts from a checkpoint whose count is at or above the
    profile's `max_pages` names a page, is complete or leaves a page to list."""
    site = _guide(150)
    checkpoint = json.dumps({"file": 0, "entry": entry, "listed": count})

    pages = await _pages(site.reader(profile(max_pages=40)), checkpoint)

    assert pages == [Page([], [], "", False)]
    # A count below the bound leaves the room that is left.
    below = json.dumps({"file": 0, "entry": entry, "listed": 37})
    assert len(_ids(await _pages(site.reader(profile(max_pages=40)), below))) == 3


async def test_a_page_with_an_unchanged_lastmod_is_not_fetched() -> None:
    """Fails when a turn requests a page whose copy has the listed `<lastmod>`, does
    not upload the page whose `<lastmod>` moved, or uploads a page without a
    `<lastmod>` whose text did not change."""
    site, loom = _guide(3), _Held()
    first = await _turn(loom, site)
    assert (first.listing, first.counts["listed"], first.counts["uploaded"]) == ("complete", 3, 3)
    assert set(loom.copies.values()) == {"2026-01-05"}

    del site.requests[:]
    site.files["/sitemap.xml"] = urlset(
        ("/guide/page-1", "2026-01-05"),
        ("/guide/page-2", "2026-02-01T08:30:00+01:00"),
        ("/guide/page-3", "2026-01-05"),
    )
    site.files["/guide/page-2"] = page("Page 2, edited", "<p>The edited text.</p>")
    second = await _turn(loom, site)

    assert site.paths() == ["/robots.txt", "/sitemap.xml", "/guide/page-2"]
    assert (second.counts["unchanged"], second.counts["uploaded"]) == (2, 1)
    put = loom.sent("put")[-1]
    assert {key: put[key] for key in ("document_id", "revision", "modified_at", "title")} == {
        "document_id": "/guide/page-2",
        "revision": "2026-02-01T08:30:00+01:00",
        "modified_at": "2026-02-01T08:30:00+01:00",
        "title": "Page 2, edited",
    }
    assert (put["source_link"], put["payload"]) == (ORIGIN + "/guide/page-2", "The edited text.")
    # A date is sent as a time with its offset, which the put op requires.
    assert loom.sent("put")[0]["modified_at"] == "2026-01-05T00:00:00+00:00"

    # Without a `<lastmod>`, and with one that is no date, the page is read each turn
    # and its revision is the SHA-256 of its text.
    undated, loom = _guide(2), _Held()
    undated.files["/sitemap.xml"] = urlset("/guide/page-1", ("/guide/page-2", "last week"))
    await _turn(loom, undated)
    text = "# Page 1\n\nThe whole text of page 1."
    assert loom.sent("put")[0]["payload"] == text
    # A page's text is Markdown, and its put says so.
    assert {put["mime_type"] for put in loom.sent("put")} == {"text/markdown"}
    assert loom.copies["/guide/page-1"] == hashlib.sha256(text.encode()).hexdigest()
    assert [put["modified_at"] for put in loom.sent("put")] == ["", ""]
    del undated.requests[:]
    again = await _turn(loom, undated)
    assert undated.paths()[2:] == ["/guide/page-1", "/guide/page-2"]
    assert (again.counts["unchanged"], again.counts["uploaded"]) == (2, 0)


# Pages at the origin's root and one to four segments below it.
_SECTIONS = (
    "/",
    "/?lang=en",
    "/blog",
    "/Guide/Install/linux",
    "/guide/install/",
    "/guide//faq",
    "/guide/guide/guide",
    "/guide/Getting%20Started",
    "/reference/api/v2/tokens?page=2",
)


async def _tags(segments: int | None, *paths: str) -> dict[str, list[str]]:
    """The tags one turn uploads with each page of `paths`, by the page's id. The
    profile sets `path_tag_segments` to `segments`, and does not name it for None."""
    files = {path: _text(number) for number, path in enumerate(paths)}
    site, loom = Site({**files, "/sitemap.xml": urlset(*paths)}), _Held()
    held = profile() if segments is None else profile(path_tag_segments=segments)
    report = await _turn(loom, site, held)
    assert (report.listing, report.counts["uploaded"]) == ("complete", len(paths))
    return {put["document_id"]: put["tags"] for put in loom.sent("put")}


async def test_the_first_segments_become_tags() -> None:
    """Fails when a page's upload does not carry `path:<segment>`, in lower case, for
    each of its first `path_tag_segments` path segments; when a tag is taken from the
    query, from an empty segment or from a segment past the count; when one tag is sent
    twice; or when a page at the site's root gets a tag."""
    assert await _tags(2, *_SECTIONS) == {
        "/": [],
        "/?lang=en": [],
        "/blog": ["path:blog"],
        "/Guide/Install/linux": ["path:guide", "path:install"],
        "/guide/install/": ["path:guide", "path:install"],
        "/guide//faq": ["path:guide", "path:faq"],
        "/guide/guide/guide": ["path:guide"],
        # A segment is tagged as the URL writes it.
        "/guide/Getting%20Started": ["path:guide", "path:getting%20started"],
        "/reference/api/v2/tokens?page=2": ["path:reference", "path:api"],
    }
    deep = "/reference/api/v2/tokens?page=2"
    assert (await _tags(1, *_SECTIONS))[deep] == ["path:reference"]
    three = await _tags(3, *_SECTIONS)
    assert three[deep] == ["path:reference", "path:api", "path:v2"]
    assert three["/Guide/Install/linux"] == ["path:guide", "path:install", "path:linux"]
    assert (three["/"], three["/blog"]) == ([], ["path:blog"])


async def test_zero_sends_no_tag() -> None:
    """Fails when a profile that does not name `path_tag_segments`, or sets it to 0,
    sends a tag with a page."""
    for segments in (None, 0):
        tags = await _tags(segments, *_SECTIONS)
        assert list(tags) == list(_SECTIONS)
        assert all(sent == [] for sent in tags.values()), segments


async def test_a_segment_over_the_bound_is_left_out() -> None:
    """Fails when a segment whose tag is over the 64 characters a put stores is sent or
    cut, which would cost the page its upload or tag it with another section's name;
    when a later segment takes its place; or when a segment whose tag is exactly 64
    characters is dropped."""
    longest, over = "a" * 59, "b" * 60
    assert len(f"path:{longest}") == 64
    assert await _tags(
        2, f"/{over}", f"/{over}/guide/page", f"/guide/{over}", f"/{longest}/{over}/page"
    ) == {
        f"/{over}": [],
        f"/{over}/guide/page": ["path:guide"],
        f"/guide/{over}": ["path:guide"],
        f"/{longest}/{over}/page": [f"path:{longest}"],
    }


async def test_the_upload_says_markdown() -> None:
    """Fails when the document the reader fetches, or its upload, declares a media
    type other than `text/markdown` for the Markdown the converter wrote, with path
    tags or without."""
    site = _guide(1)
    for held in (profile(), profile(path_tag_segments=1)):
        document = await site.reader(held).fetch("/guide/page-1", deadline=_soon())
        assert (document.mime_type, document.text) == (
            "text/markdown",
            "# Page 1\n\nThe whole text of page 1.",
        )
        loom = _Held()
        await _turn(loom, site, held)
        assert [put["mime_type"] for put in loom.sent("put")] == ["text/markdown"]


def test_the_option_changes_the_digest() -> None:
    """Fails when two profiles that differ only in `path_tag_segments` have one digest,
    so a source approved on one is claimed with the other; when a profile that does not
    name the option loses the digest its sources are approved on; when a profile that
    writes the default out has the digest of the file that does not; or when a value
    outside 0 to 3 starts the process."""
    plain = profile()
    # The digest of this profile as a worker without the option prints it.
    assert plain.digest == "705ce0d35d619d411d3090129f2c3dd151b6c1fda6d9769e7956b24ae80fef5d"
    # The digest is of the file's JSON, so a default written out is another digest.
    digests = {profile(path_tag_segments=count).digest for count in (0, 1, 2, 3)}
    assert len(digests) == 4 and plain.digest not in digests
    for bad in (-1, 4, "1", True, False, None, [1]):
        with pytest.raises(ValueError):
            Site({}).site(profile(path_tag_segments=bad))
        # A value the reader refuses is no spelling of the profile without the option.
        assert profile(path_tag_segments=bad).digest != plain.digest


async def test_a_404_is_gone_only_while_the_sitemap_was_readable() -> None:
    """Fails when a page is reported gone on anything but its own 404 or 410, by a
    reader whose listing did not read the sitemap, or when the sitemap does not answer
    again after the page's not-found answer; when a wait the origin asks for does not
    end the turn; or when a failed fetch retires a copy."""
    site = _guide(3)
    del site.files["/guide/page-2"]
    reader = site.reader()
    assert await reader.removed("/guide/page-2", deadline=_soon()) == "unknown"
    assert site.requests == []

    await _pages(reader)
    assert await reader.removed("/guide/page-2", deadline=_soon()) == "gone"
    assert await reader.removed("/guide/page-1", deadline=_soon()) == "present"
    site.answers["/guide/page-3"] = [httpx.Response(410)]
    assert await reader.removed("/guide/page-3", deadline=_soon()) == "gone"
    for answer in (
        httpx.Response(403),
        httpx.Response(500),
        httpx.Response(502),
        httpx.Response(302, headers={"location": ORIGIN + "/guide/"}),
    ):
        site.answers["/guide/page-3"] = [answer]
        assert await reader.removed("/guide/page-3", deadline=_soon()) == "unknown"
    # A wait the origin asks for, of the page or of the sitemap after its 404, ends the
    # turn as at any step, with the answer the turn reports.
    for asked, path, answer in (
        ("/guide/page-3", "/guide/page-3", httpx.Response(429, headers={"retry-after": "30"})),
        ("/guide/page-3", "/guide/page-3", httpx.Response(503, headers={"retry-after": "30"})),
        ("/guide/page-2", "/sitemap.xml", httpx.Response(429, headers={"retry-after": "30"})),
    ):
        site.answers[path] = [answer]
        with pytest.raises(ReaderError, match="^rate_limited$") as raised:
            await reader.removed(asked, deadline=_soon())
        assert raised.value.observation == observation(answer.status_code, answer.headers)

    # After the page's 404 the sitemap must answer again: an origin that lost the site
    # answers 404, or its own start page, for every path.
    for lost in (
        httpx.Response(404),
        httpx.Response(200, content=b"<html><body>Welcome</body></html>", headers=_HTML),
        httpx.Response(200, content=b"<!DOCTYPE html><html></html>", headers=_HTML),
    ):
        site.answers["/sitemap.xml"] = [lost]
        assert await reader.removed("/guide/page-2", deadline=_soon()) == "unknown"
    site.lost = True
    assert await reader.removed("/guide/page-1", deadline=_soon()) == "unknown"
    site.lost, site.down = False, True
    assert await reader.removed("/guide/page-2", deadline=_soon()) == "unknown"

    # Through the engine: a page the sitemap still names and the origin no longer
    # serves loses its copy; under an origin that lost the site no copy does.
    site, loom = _guide(3), _Held()
    await _turn(loom, site)
    del site.files["/guide/page-2"]
    site.files["/sitemap.xml"] = urlset(*((f"/guide/page-{n}", "2026-03-01") for n in (1, 2, 3)))
    report = await _turn(loom, site)
    assert (report.error, report.retired, loom.retired) == ("", 1, ["/guide/page-2"])

    site.lost = True
    report = await _turn(loom, site)
    assert (report.error, report.listing, report.retired) == ("upstream_unavailable", "partial", 0)
    assert sorted(loom.copies) == ["/guide/page-1", "/guide/page-3"]


_ROBOTS = b"""# Rules for every agent.
User-agent: *
Disallow: /guide/private
Allow: /guide/private/open
Disallow: /*.json$
Disallow: /search?

User-agent: other-agent
Disallow: /
"""
_LISTED = (
    "/guide/page-1",
    "/guide/private/notes",
    "/guide/%70rivate/encoded",
    "/guide/private/open/faq",
    "/guide/data.json",
    "/guide/data.json.html",
    "/search?q=agent",
)


async def test_robots_disallow_is_honoured(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a page `robots.txt` disallows for the reader's agent is listed,
    fetched or probed, when a longer `Allow` or the reader's own group does not win,
    when rules that could not be read are taken as no rules, or when a request names
    another agent or carries a credential."""
    site = Site({"/sitemap.xml": urlset(*_LISTED), "/robots.txt": _ROBOTS})
    reader = site.reader()

    assert _ids(await _pages(reader)) == [
        "/guide/page-1",
        "/guide/private/open/faq",
        "/guide/data.json.html",
    ]
    asked = len(site.requests)
    for disallowed in ("/guide/private/notes", "/guide/%70rivate/encoded", "/guide/data.json"):
        with pytest.raises(ReaderError, match="^protocol$"):
            await reader.fetch(disallowed, deadline=_soon())
        assert await reader.removed(disallowed, deadline=_soon()) == "unknown"
    assert len(site.requests) == asked
    for request in site.requests:
        assert request.headers["user-agent"] == AGENT
        assert not {"authorization", "cookie"} & set(request.headers)

    # A byte order mark before the first line, here the one that opens the `*` group,
    # is no part of that line's key.
    site.files["/robots.txt"] = b"\xef\xbb\xbf" + _ROBOTS.split(b"\n", 1)[1]
    assert len(_ids(await _pages(site.reader()))) == 3

    # A group that names the reader's agent is the one it follows.
    own = f"\nUser-agent: {AGENT.upper()}\nUser-agent: third-agent\nDisallow: /guide/page-1\n"
    site.files["/robots.txt"] = _ROBOTS + own.encode()
    assert _ids(await _pages(site.reader())) == [path for path in _LISTED if "page-1" not in path]
    # It is followed when it sets no rule too: the reader is allowed, the rest are not.
    only = f"User-agent: {AGENT}\nDisallow:\n\nUser-agent: *\nDisallow: /\n"
    site.files["/robots.txt"] = only.encode()
    assert _ids(await _pages(site.reader())) == list(_LISTED)

    rules = robots_rules("User-agent: *\nDisallow: /a\nAllow: /a/b\nDisallow: /a/b/c$\nDisallow:\n")
    paths = ("/x", "/a", "/ab", "/a/b", "/a/b/c", "/a/b/c/d", "/%61/z")
    assert [robots_allows(rules, path) for path in paths] == [
        True,
        False,
        False,
        True,
        False,
        True,
        False,
    ]

    # Rules behind a failure, a redirect or the reader's bound are unknown: the turn
    # ends there. A `robots.txt` that is not found sets no rule.
    monkeypatch.setattr(sitemap, "MAX_ROBOTS_BYTES", 400)
    for answer, code in (
        (httpx.Response(500), "upstream_unavailable"),
        (httpx.Response(429), "rate_limited"),
        (httpx.Response(301, headers={"location": ORIGIN + "/robots"}), "protocol"),
        (httpx.Response(200, content=b"# " + b"x" * 400 + b"\n" + _ROBOTS), "protocol"),
    ):
        unread = Site({"/sitemap.xml": urlset(*_LISTED)})
        unread.answers["/robots.txt"] = [answer]
        with pytest.raises(ReaderError, match=f"^{code}$"):
            await _pages(unread.reader())
        assert unread.paths() == ["/robots.txt"]
    for status in (404, 403):
        open_site = Site({"/sitemap.xml": urlset(*_LISTED)})
        open_site.answers["/robots.txt"] = [httpx.Response(status)]
        assert len(_ids(await _pages(open_site.reader()))) == len(_LISTED)


async def test_a_sitemap_file_robots_disallows_is_not_requested() -> None:
    """Fails when a sitemap file `robots.txt` disallows for the reader's agent is
    requested, when a disallowed sitemap does not end the turn, when a copy is retired
    on it, or when a listing that left a disallowed file of an index unread is complete."""
    closed = _guide(3)
    closed.files["/robots.txt"] = b"User-agent: *\nDisallow: /\n"
    reader = closed.reader()
    with pytest.raises(ReaderError, match="^protocol$"):
        await _pages(reader)
    assert await reader.removed("/guide/page-9", deadline=_soon()) == "unknown"
    assert closed.paths() == ["/robots.txt"]

    loom = _Held()
    loom.copies["/guide/old"] = "2025-12-01"
    report = await _turn(loom, closed)
    assert (report.error, report.retired, loom.retired) == ("protocol", 0, [])

    partly = _guide(3)
    partly.files |= {
        "/robots.txt": b"User-agent: *\nDisallow: /sitemaps/hidden\n",
        "/sitemap.xml": index("/sitemaps/pages.xml", "/sitemaps/hidden.xml"),
        "/sitemaps/pages.xml": urlset("/guide/page-1", "/guide/page-2"),
        "/sitemaps/hidden.xml": urlset("/guide/page-3"),
    }
    pages = await _pages(partly.reader())
    assert _ids(pages) == ["/guide/page-1", "/guide/page-2"]
    assert partly.paths() == ["/robots.txt", "/sitemap.xml", "/sitemaps/pages.xml"]
    assert not any(listed.complete or listed.gone for listed in pages)


async def test_a_page_is_read_up_to_its_bound_and_cut() -> None:
    """Fails when a page longer than `max_page_bytes` is read to its end or copied
    short, when a body that is not `text/html` or is compressed is read at all, or
    when one such page ends the turn."""
    site = _guide(4)
    held = profile(max_page_bytes=10_000)
    reader = site.reader(held)
    await _pages(reader)

    answer, read = _streamed(_paragraphs(1000), _HTML)
    site.answers["/guide/page-1"] = [answer]
    with pytest.raises(ReaderError, match="^too_large$"):
        await reader.fetch("/guide/page-1", deadline=_soon())
    assert len(read) == 11

    for headers, code in (
        ({**_HTML, "content-length": "10001"}, "too_large"),
        ({"content-type": "application/pdf"}, "protocol"),
        ({}, "protocol"),
        ({**_HTML, "content-encoding": "gzip"}, "protocol"),
    ):
        answer, read = _streamed(_paragraphs(5), headers)
        site.answers["/guide/page-1"] = [answer]
        with pytest.raises(ReaderError, match=f"^{code}$"):
            await reader.fetch("/guide/page-1", deadline=_soon())
        assert read == []
    # A character set outside the reader's list is not decoded.
    answer, read = _streamed(_paragraphs(5), {"content-type": "text/html; charset=utf-7"})
    site.answers["/guide/page-1"] = [answer]
    with pytest.raises(ReaderError, match="^protocol$"):
        await reader.fetch("/guide/page-1", deadline=_soon())

    # A page at the bound is copied whole.
    answer, read = _streamed(_paragraphs(10), _HTML)
    site.answers["/guide/page-1"] = [answer]
    fetched = await reader.fetch("/guide/page-1", deadline=_soon())
    assert fetched.text == "\n\n".join(["x" * 993] * 10)

    # Through the engine: each such page is counted and the turn goes on.
    site.answers["/guide/page-1"] = [_streamed(_paragraphs(1000), _HTML)[0]]
    site.answers["/guide/page-2"] = [
        _streamed(_paragraphs(5), {"content-type": "application/pdf"})[0]
    ]
    site.answers["/guide/page-3"] = [
        httpx.Response(302, headers={"location": ORIGIN + "/guide/page-4"})
    ]
    loom = _Held()
    report = await _turn(loom, site, held)
    assert (report.error, report.listing) == ("", "complete")
    assert (report.counts["too_large"], report.counts["failed"]) == (1, 2)
    assert sorted(loom.copies) == ["/guide/page-4"]


async def test_requests_go_one_at_a_time_with_the_delay_between() -> None:
    """Fails when two requests of a turn are open at once, or when any request after
    the first is sent without the profile's delay before it."""
    site = _guide(3)
    reader = site.reader(profile(delay_ms=350))
    await _pages(reader)

    await asyncio.gather(
        *(reader.fetch(f"/guide/page-{number}", deadline=_soon()) for number in (1, 2, 3)),
        reader.removed("/guide/page-9", deadline=_soon()),
    )

    assert site.most_inside == 1
    assert len(site.requests) == 7
    assert site.waits == [0.35] * 6


@pytest.mark.parametrize(
    ("answer", "code"),
    [
        (httpx.Response(429), "rate_limited"),
        (httpx.Response(503, headers={"retry-after": "120"}), "rate_limited"),
        (httpx.Response(503), "upstream_unavailable"),
        (httpx.Response(502), "upstream_unavailable"),
        (httpx.Response(504), "upstream_unavailable"),
    ],
)
async def test_a_wait_or_an_outage_at_the_origin_ends_the_turn(
    answer: httpx.Response, code: str
) -> None:
    """Fails when a 429, a 502, 503 or 504 or a failed connection is counted against
    one page, read as a missing sitemap file, or ends the turn on another code."""
    site = _guide(2)
    reader = site.reader()
    await _pages(reader)
    for path in ("/guide/page-1", "/sitemap.xml"):
        site.answers[path] = [httpx.Response(answer.status_code, headers=answer.headers)]
    with pytest.raises(ReaderError, match=f"^{code}$"):
        await reader.fetch("/guide/page-1", deadline=_soon())
    with pytest.raises(ReaderError, match=f"^{code}$"):
        await _pages(reader)

    site.down = True
    with pytest.raises(ReaderError, match="^upstream_unavailable$"):
        await reader.fetch("/guide/page-1", deadline=_soon())
    site.down = False
    with pytest.raises(ReaderError, match="^timeout$"):
        await reader.fetch("/guide/page-1", deadline=asyncio.get_running_loop().time() - 1)


async def test_a_page_that_answers_500_is_counted_and_the_turn_goes_on() -> None:
    """Fails when a page that answers 500 on every turn ends the turn, keeps a page the
    sitemap names after it from being imported or updated, or loses its copy; or when a
    sitemap file that answers 500 is read as one failed page."""
    site = _guide(4)
    reader = site.reader()
    await _pages(reader)
    for path in ("/guide/page-2", "/guide/page-2", "/sitemap.xml"):
        site.answers.setdefault(path, []).append(httpx.Response(500))
    with pytest.raises(ReaderError, match="^protocol$"):
        await reader.fetch("/guide/page-2", deadline=_soon())
    assert await reader.removed("/guide/page-2", deadline=_soon()) == "unknown"
    with pytest.raises(ReaderError, match="^upstream_unavailable$"):
        await _pages(reader)

    # Through the engine: the first import passes the page on each turn.
    loom = _Held()
    for _ in range(2):
        site.answers["/guide/page-2"] = [httpx.Response(500)]
        report = await _turn(loom, site)
        assert (report.error, report.listing, report.counts["failed"]) == ("", "complete", 1)
        assert sorted(loom.copies) == ["/guide/page-1", "/guide/page-3", "/guide/page-4"]
    await _turn(loom, site)
    assert len(loom.copies) == 4

    # A page that has a copy keeps it, and the pages after it are updated.
    site.files["/sitemap.xml"] = urlset(*((f"/guide/page-{n}", "2026-03-01") for n in range(1, 5)))
    for _ in range(2):
        # The fetch and the removal check that follows it.
        site.answers["/guide/page-2"] = [httpx.Response(500), httpx.Response(500)]
        report = await _turn(loom, site)
        assert (report.error, report.listing, report.retired) == ("", "complete", 0)
        assert (report.counts["failed"], loom.retired) == (1, [])
    assert loom.copies == {
        "/guide/page-1": "2026-03-01",
        "/guide/page-2": "2026-01-05",
        "/guide/page-3": "2026-03-01",
        "/guide/page-4": "2026-03-01",
    }


def test_a_profile_cannot_relax_a_network_rule() -> None:
    """Fails when a profile is admitted with an origin that is not https, a credential
    file, a key the reader does not name, a delay under the floor, a bound over its
    ceiling or without its two bounds, or a path that could name another origin."""
    assert isinstance(Site({}).site(profile(delay_ms=200, max_pages=50_000)), SitemapSite)
    for keys in (
        {"delay_ms": 199},
        {"delay_ms": 0},
        {"max_pages": 50_001},
        {"max_pages": 0},
        {"max_pages": "10"},
        {"max_page_bytes": 4_000_001},
        {"follow_redirects": True},
        {"allow_private_addresses": True},
        {"user_agent": "another-agent"},
        {"verify_tls": False},
        {"sitemap_path": "https://other.example.com/sitemap.xml"},
        {"sitemap_path": "//other.example.com/sitemap.xml"},
        {"sitemap_path": "sitemap.xml"},
        {"sitemap_path": "/maps/../sitemap.xml"},
        {"include_prefixes": []},
        {"include_prefixes": ["guide/"]},
        {"exclude_prefixes": "/private/"},
        {"credential_file": "/run/credentials/docs-token"},
    ):
        with pytest.raises(ValueError):
            Site({}).site(profile(**keys))
    for document in (
        {"reader": "sitemap", "origin": ORIGIN, "max_pages": 10},
        {"reader": "sitemap", "origin": ORIGIN, "max_page_bytes": 10_000},
        {"reader": "sitemap", "max_pages": 10, "max_page_bytes": 10_000},
    ):
        with pytest.raises(ValueError):
            SitemapSite(parse_profile(json.dumps(document).encode()))
    with pytest.raises(ValueError):
        profile(origin="http://docs.example.com")
    # The reader refuses the origin itself, whatever built the profile.
    held = profile()
    plain = service_backend.Upstream("http://docs.example.com", None)
    with pytest.raises(ValueError):
        SitemapSite(Profile(held.reader, held.digest, held.config, plain))


def test_check_prints_a_sitemap_profiles_digest_and_opens_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Fails when the worker does not run the `sitemap` reader, when `--check` builds a
    transport or does not print the profile's digest, or when a profile the reader
    does not admit starts the process."""
    assert service_backend.READERS["sitemap"] is SitemapSite

    def opened(*_: object, **__: object) -> None:
        raise AssertionError("--check opened a transport")

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", opened)
    profiles = tmp_path / "profiles"
    profiles.mkdir()
    document = {"reader": "sitemap", "origin": ORIGIN, "max_pages": 500, "max_page_bytes": 500_000}
    (profiles / "docs.json").write_text(json.dumps(document))
    config = tmp_path / "config.json"
    config.write_text(
        json.dumps(
            {
                "loom_origin": "https://loom.example.com",
                "loom_token_file": str(tmp_path / "loom-token"),
                "org": "acme",
                "profiles_dir": str(profiles),
            }
        )
    )
    monkeypatch.setenv(sync_main.CONFIG_VARIABLE, str(config))
    monkeypatch.setattr(sys, "argv", ["loom-source-sync", "--check"])
    # What `main` sets for its process is put back: the umask and the log level.
    package = logging.getLogger("loom_source_worker")
    level, umask = package.level, os.umask(0)
    try:
        sync_main.main()
        digest = parse_profile(json.dumps(document).encode()).digest
        assert capsys.readouterr().out == f"{digest}  docs.json\n"

        (profiles / "docs.json").write_text(json.dumps({**document, "delay_ms": 0}))
        with pytest.raises(SystemExit) as stopped:
            sync_main.main()
        assert stopped.value.code == "loom-source-sync: invalid reader profile"
    finally:
        os.umask(umask)
        package.setLevel(level)


class _Opened(httpx.AsyncBaseTransport):
    """A transport that counts how often it was closed."""

    def __init__(self, **options: Any) -> None:
        self.options, self.closed = options, 0

    async def aclose(self) -> None:
        self.closed += 1


async def test_the_backend_closes_the_transport_a_sitemap_profile_built(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fails when the transport a sitemap profile built for its turns stays open after
    the backend closed, when a profile builds one a turn, or when a transport the
    reader class was given is closed."""
    built: list[_Opened] = []

    def build(**options: Any) -> _Opened:
        built.append(_Opened(**options))
        return built[-1]

    monkeypatch.setattr(httpx, "AsyncHTTPTransport", build)
    held = profile()
    binding = dataclasses.replace(BINDING, profile_digest=held.digest)
    backend = ServiceBackend([held])
    # A backend that ran no turn built nothing, and closes nothing.
    await backend.aclose()
    assert built == []

    backend = ServiceBackend([held])
    await backend.bind(binding)
    await backend.bind(binding)
    assert [opened.options for opened in built] == [{"retries": 0, "trust_env": False}]
    await backend.aclose()
    await backend.aclose()
    assert built[0].closed == 1

    given = _Opened()
    backend = ServiceBackend([held], {"sitemap": partial(SitemapSite, transport=given)})
    await backend.bind(binding)
    await backend.aclose()
    assert given.closed == 0


async def test_an_origin_outage_resumes_from_the_checkpoint() -> None:
    """Fails when a turn the origin fails does not end `rate_limited` or
    `upstream_unavailable`, when the turn after it lists again what the checkpoint
    passed, when the import of 200 pages does not complete, or when a copy is retired
    on the way."""
    files = {f"/guide/page-{number:03}": _text(number) for number in range(200)}
    paths = sorted(files)
    site = Site(
        {
            **files,
            "/sitemap.xml": index(*(f"/sitemaps/{part}.xml" for part in range(4))),
            **{
                f"/sitemaps/{part}.xml": urlset(
                    *((path, "2026-01-05") for path in paths[part * 50 : part * 50 + 50])
                )
                for part in range(4)
            },
        }
    )
    # Three fetches in the middle of the import fail, each in its own turn.
    site.answers["/guide/page-090"] = [
        httpx.Response(503),
        httpx.Response(503, headers={"retry-after": "60"}),
        httpx.Response(503),
    ]
    loom = _Held()
    errors: list[str] = []
    resumed_at: list[str] = []

    for _ in range(12):
        del site.requests[:]
        started = loom.checkpoint
        report = await _turn(loom, site)
        errors.append(report.error)
        assert report.retired == 0 and loom.retired == []
        if started:
            resumed_at.append(started)
            # A turn that goes on from a checkpoint reads no file before it.
            before = json.loads(started)["file"]
            read = [path for path in site.paths() if path.startswith("/sitemaps/")]
            assert read[0] == f"/sitemaps/{before}.xml"
        if report.listing == "complete":
            break

    assert [error for error in errors if error] == [
        "upstream_unavailable",
        "rate_limited",
        "upstream_unavailable",
    ]
    # Each failed turn left the checkpoint its last landed page set, and the turns
    # after it went on from there: page 90 is in the second file.
    assert resumed_at[:4] == ['{"file":1,"entry":0,"listed":50}'] * 4
    assert sorted(loom.copies) == paths and report.listing == "complete"
    assert len(loom.sent("put")) == 200

    # The next full listing reads the sitemap whole, uploads nothing and retires nothing.
    del site.requests[:]
    report = await _turn(loom, site)
    assert (report.listing, report.counts["unchanged"], report.counts["uploaded"]) == (
        "complete",
        200,
        0,
    )
    assert (report.retired, len(site.requests)) == (0, 6)


# A page's Markdown source: a fenced block whose first line would be a heading, the
# title, and a table.
_GUIDE_MD = "```text\n# not the title\n```\n\n# The guide ##\n\n| a | b |\n|---|---|\n| 1 | 2 |\n"
_MARKDOWN_ACCEPT = "text/markdown, text/x-markdown"


class _Named(_Held):
    """`_Held` whose `stored` answers only the copies a call names, as a server that
    reads `document_ids` does, or every copy for a call that names none."""

    async def stored(self, arguments: dict[str, Any]) -> dict[str, Any]:
        answer = await super().stored(arguments)
        named = arguments.get("document_ids")
        if named is not None:
            answer["items"] = [item for item in answer["items"] if item["document_id"] in named]
        return answer


def _reports(reader: SourceReader) -> ReportsOptions:
    assert isinstance(reader, ReportsOptions)
    return reader


def _markdown_site() -> Site:
    """Pages with a Markdown source beside them, one under a directory's root document,
    and one with HTML alone."""
    return Site(
        {
            "/sitemap.xml": urlset("/guide", "/docs/", "/plain"),
            "/guide": page("Guide", "<h1>Guide</h1><p>HTML guide.</p>"),
            "/guide.md": _GUIDE_MD.encode(),
            "/docs/": page("Docs", "<h1>Docs</h1>"),
            "/docs/index.md": b"# Docs\n\nThe docs, as written.\n",
            "/plain": page("Plain", "<h1>Plain</h1><p>Only HTML.</p>"),
        }
    )


def _alternates(**keys: Any) -> Profile:
    return profile(markdown_alternate={"mode": "suffix", **keys})


async def test_a_pages_markdown_source_is_stored_as_written() -> None:
    """Fails when a page with a Markdown source is stored from its HTML, when the text
    differs from the source by a byte, when the link or id is the source's and not the
    page's, when the title is a heading inside a fenced block or keeps its closing run,
    when a page whose path ends in `/` does not read its root document, or when the
    source is asked for as anything but Markdown."""
    site = _markdown_site()
    reader = site.reader(_alternates())

    guide = await reader.fetch("/guide", deadline=_soon())
    assert (guide.id, guide.link, guide.title, guide.text) == (
        "/guide",
        ORIGIN + "/guide",
        "The guide",
        _GUIDE_MD,
    )
    assert (guide.mime_type, guide.revision) == (
        "text/markdown",
        hashlib.sha256(_GUIDE_MD.encode()).hexdigest(),
    )
    docs = await reader.fetch("/docs/", deadline=_soon())
    assert (docs.id, docs.link, docs.title, docs.text) == (
        "/docs/",
        ORIGIN + "/docs/",
        "Docs",
        "# Docs\n\nThe docs, as written.\n",
    )
    assert _reports(reader).counters() == {"markdown_stored": 2}
    # The page itself is not asked for, and its source is asked for as Markdown.
    assert site.paths() == ["/robots.txt", "/guide.md", "/docs/index.md"]
    assert [request.headers["accept"] for request in site.requests[1:]] == [_MARKDOWN_ACCEPT] * 2

    # A source named by another suffix, and another root document.
    site.files |= {"/guide.markdown": b"# Other\n", "/docs/README.md": b"# Readme\n"}
    other = site.reader(_alternates(suffix=".markdown", root_document="README.md"))
    assert (await other.fetch("/guide", deadline=_soon())).text == "# Other\n"
    assert (await other.fetch("/docs/", deadline=_soon())).text == "# Readme\n"


async def test_a_page_without_a_markdown_source_is_converted_and_counted() -> None:
    """Fails when a page whose source is missing, or answers HTML, is not stored from
    its HTML page, is not counted as a fallback, is reported gone, or retires a copy, or
    when a page whose HTML is not read either is counted as a fallback."""
    site = _markdown_site()
    reader = site.reader(_alternates())
    await _pages(reader)

    plain = await reader.fetch("/plain", deadline=_soon())
    assert (plain.id, plain.text) == ("/plain", "# Plain\n\nOnly HTML.")
    site.answers["/guide.md"] = [httpx.Response(200, content=b"<p>Not it.</p>", headers=_HTML)]
    guide = await reader.fetch("/guide", deadline=_soon())
    assert (guide.id, guide.title, guide.text) == ("/guide", "Guide", "# Guide\n\nHTML guide.")
    assert _reports(reader).counters() == {"markdown_fallback": 2}
    for path in ("/plain", "/guide"):
        assert await reader.removed(path, deadline=_soon()) == "present"
    # A page that is not read as HTML either is no fallback.
    with pytest.raises(ReaderError, match="^protocol$"):
        await reader.fetch("/missing", deadline=_soon())
    assert _reports(reader).counters() == {"markdown_fallback": 2}

    # Through the engine: the copies stay, and the last commit reports the counts.
    loom = _Named()
    loom.copies = {"/plain": "older", "/guide": "older", "/docs/": "older"}
    report = await _turn(loom, _markdown_site(), _alternates())
    assert loom.retired == [] and sorted(loom.copies) == ["/docs/", "/guide", "/plain"]
    commits = loom.sent("commit")
    assert commits[-1]["reader_stats"] == {"markdown_stored": 2, "markdown_fallback": 1}
    assert report.reader_stats == commits[-1]["reader_stats"]
    assert not any("reader_stats" in commit for commit in commits[:-1])


async def test_one_redirect_inside_the_origin_is_followed_and_keyed_by_its_target() -> None:
    """Fails when a redirect to a page the reader may read is not followed one hop,
    when the document is not keyed and linked by the page it moved to or takes the
    listed path's `<lastmod>`, when a redirect to another origin, to an excluded path,
    to a path `robots.txt` disallows or to a second redirect is followed or not
    counted, when a page whose redirect was followed does not name where it moved, also
    when it failed there, when one whose redirect was not followed or whose target was
    not found or redirected again is said to have moved, or when anything is followed or
    counted without the option."""
    site = Site(
        {
            "/sitemap.xml": urlset(
                ("/old", "2026-01-01"),
                ("/new", "2026-02-02"),
                *("/away", "/hidden", "/robot", "/a", "/pdf", "/lost"),
            ),
            "/robots.txt": b"User-agent: *\nDisallow: /blocked\n",
            "/new": page("New", "<h1>New</h1><p>Moved here.</p>"),
            "/blocked": page("Blocked", "<p>Not for the reader.</p>"),
            "/private/new": page("Private", "<p>Excluded.</p>"),
        }
    )
    site.answers["/manual.pdf"] = [
        httpx.Response(200, content=b"%PDF-1.7", headers={"content-type": "application/pdf"})
    ]
    site.redirects = {
        "/old": "/new",
        "/away": "https://other.example.com/new",
        "/hidden": "/private/new",
        "/robot": ORIGIN + "/blocked",
        "/a": "/b",
        "/b": "/c",
        "/pdf": "/manual.pdf",
        "/lost": "/missing",
    }
    reader = site.reader(profile(follow_redirects="same_origin", exclude_prefixes=["/private/"]))
    await _pages(reader)

    moved = await reader.fetch("/old", deadline=_soon())
    assert (moved.id, moved.link, moved.text, moved.revision) == (
        "/new",
        ORIGIN + "/new",
        "# New\n\nMoved here.",
        "2026-02-02",
    )
    for refused in ("/away", "/hidden", "/robot", "/a", "/pdf", "/lost"):
        with pytest.raises(ReaderError, match="^protocol$"):
            await reader.fetch(refused, deadline=_soon())
    assert _reports(reader).counters() == {
        "redirects_followed": 3,
        "redirects_refused_other_origin": 1,
        "redirects_refused_excluded": 2,
        "redirects_refused_second_hop": 1,
    }
    assert not {"/private/new", "/blocked", "/c"} & set(site.paths())
    assert all(request.url.host == str(PIN) for request in site.requests)
    # Only a redirect that was followed to a page that is there names where a page
    # moved, also when that page is no HTML.
    assert isinstance(reader, FollowsMoves)
    moved = ("/old", "/away", "/hidden", "/robot", "/a", "/new", "/pdf", "/lost")
    assert [reader.moved_to(path) for path in moved] == [
        "/new",
        *(None, None, None, None, None),
        "/manual.pdf",
        None,
    ]
    # A page that redirects is never gone.
    assert await reader.removed("/old", deadline=_soon()) == "unknown"

    plain = site.reader()
    await _pages(plain)
    with pytest.raises(ReaderError, match="^protocol$"):
        await plain.fetch("/old", deadline=_soon())
    assert _reports(plain).counters() == {}


async def test_a_moved_page_retires_the_copy_at_its_listed_path() -> None:
    """Fails when the copy of a page held at its listed path stays once the page is
    stored at the path it moved to, when a full listing reports the moved copy absent,
    or when two listed paths that move to one page write it twice."""
    site = Site(
        {
            "/sitemap.xml": urlset("/old", "/older"),
            "/new": page("New", "<h1>New</h1><p>Moved here.</p>"),
        }
    )
    site.redirects = {"/old": "/new", "/older": "/new"}
    loom = _Named()
    loom.copies["/old"] = "before the move"

    report = await _turn(loom, site, profile(follow_redirects="same_origin"))

    assert (report.error, report.listing) == ("", "complete")
    assert loom.retired == ["/old"] and list(loom.copies) == ["/new"]
    assert [put["document_id"] for put in loom.sent("put")] == ["/new"]
    assert [put["source_link"] for put in loom.sent("put")] == [ORIGIN + "/new"]
    assert (report.counts["uploaded"], report.counts["unchanged"]) == (1, 1)
    observed = [seen for commit in loom.sent("commit") for seen in commit["observations"]]
    assert observed == [{"document_id": "/old", "kind": "gone"}]
    assert report.reader_stats == {"redirects_followed": 2}


async def test_a_moved_page_with_a_markdown_source_is_stored_from_it_once() -> None:
    """Fails when a page reached through a redirect is stored from its HTML although it
    has a Markdown source, so the copy changes with the path it was read through, or
    when a turn after the first sends a put for a page that did not change."""
    site = Site(
        {
            "/sitemap.xml": urlset("/old", "/new"),
            "/new": page("New", "<h1>New</h1><p>Moved here.</p>"),
            "/new.md": b"# New\n\nMoved here, as written.\n",
        }
    )
    site.redirects = {"/old": "/new"}
    held = profile(markdown_alternate={"mode": "suffix"}, follow_redirects="same_origin")
    loom = _Named()

    first = await _turn(loom, site, held)

    assert loom.copies == {"/new": hashlib.sha256(site.files["/new.md"]).hexdigest()}
    assert {put["payload"] for put in loom.sent("put")} == {site.files["/new.md"].decode()}
    assert first.reader_stats == {"markdown_stored": 2, "redirects_followed": 1}
    assert "/new" not in site.paths()
    puts = len(loom.sent("put"))

    second = await _turn(loom, site, held)

    assert len(loom.sent("put")) == puts and second.counts["unchanged"] == 2
    assert (second.error, second.listing, loom.retired) == ("", "complete", [])


async def test_a_matching_leading_note_is_removed_and_nothing_else() -> None:
    """Fails when a blockquote at the top of a page, below its title, whose first line
    starts with the profile's prefix is kept, when anything else of the page changes,
    or when a blockquote below other text or one that does not match is removed."""
    noted = "# Title\n\n> Note: generated from the source\n> more of the note\n\nThe body.\n"
    site = Site({"/guide": page("G", "<p>g</p>"), "/guide.md": noted.encode()})
    held = profile(markdown_alternate={"mode": "suffix"}, drop_leading_blockquote_prefix="Note:")
    reader = site.reader(held)
    document = await reader.fetch("/guide", deadline=_soon())
    assert (document.title, document.text) == ("Title", "# Title\n\nThe body.\n")
    assert _reports(reader).counters() == {"markdown_stored": 1, "leading_notes_stripped": 1}

    strip = sitemap._strip_leading_note
    for text in (
        "# Title\n\nA paragraph.\n\n> Note: a quote below it.\n",
        "# Title\n\n> Warning: another note.\n\nThe body.\n",
        "## Section\n\n> Note: under a second-level heading.\n",
        "    > Note: inside a code block.\n",
        "",
    ):
        assert strip(text, "Note:") == (text, False)
    for text, kept in (
        # No title, blank lines first, a quote whose lines run on without `>`.
        ("\n\n> Note: one\nruns on\n> and on\n\nBody.", "\n\nBody."),
        # Quote lines with nothing after `>`, and line ends of either kind.
        ("# T\r\n\r\n>Note: tight\r\n>\r\n> after\r\n\r\nBody.\r\n", "# T\r\n\r\nBody.\r\n"),
        # A note that is the whole page.
        ("# T\n\n> Note: all of it\n", "# T\n\n"),
    ):
        assert strip(text, "Note:") == (kept, True)


async def test_the_leading_note_rule_reads_only_a_markdown_source() -> None:
    """Fails when a page read as HTML loses text to the leading-note rule, a quote or a
    paragraph that starts with `>` as text, or when a profile is admitted that sets the
    rule without `markdown_alternate`, where it would remove nothing."""
    quoted = "<h1>Title</h1><blockquote><p>Note: generated</p></blockquote><p>Body</p>"
    literal = "<p>&gt; Note: written as text</p><p>Body</p>"
    site = Site({"/quoted": page("Q", quoted), "/literal": page("L", literal)})
    held = profile(markdown_alternate={"mode": "suffix"}, drop_leading_blockquote_prefix="Note:")
    reader = site.reader(held)
    document = await reader.fetch("/quoted", deadline=_soon())
    assert document.text == "# Title\n\nNote: generated\n\nBody"
    document = await reader.fetch("/literal", deadline=_soon())
    assert document.text == "> Note: written as text\n\nBody"
    assert _reports(reader).counters() == {"markdown_fallback": 2}
    with pytest.raises(ValueError, match="drop_leading_blockquote_prefix needs markdown_alternate"):
        site.site(profile(drop_leading_blockquote_prefix="Note:"))


async def test_the_markdown_index_names_the_form_of_a_pages_source() -> None:
    """Fails when a page whose source the index links only in the other form, `/e.md`
    for page `/e/` or `/f/index.md` for page `/f`, is not read from it, when a page whose
    source the index links in its own form, or not at all, is read from any source but
    the one the suffix rule names, when a link to another origin, by http or https, is
    requested or not counted, when another link that is no page of the origin is
    counted, when the index is read more than once a turn, or when an index that is not
    found or that the origin's rules disallow is asked for or not counted."""
    index_text = (
        "# Docs\n\n- [A](/a.md): the first page\n- [B](https://other.example.com/b.md)\n"
        '- [C first](/c/.md)\n- [C](<c/index.md> "Section C")\n- [Home](/)\n'
        "- [E](/e.md)\n- [F](/f/index.md)\n- [G](/g/index.md)\n- [G](/g.md)\n"
        "- [Port](https://docs.example.com:8443/h.md)\n- [Mail](mailto:docs@example.com)\n"
        "- [Plain](http://docs.example.com/i.md)\n- [Named](https://reader@docs.example.com/j.md)\n"
        "- [Away](http://other.example.com/k.md)\n"
    )
    files = {
        "/llms.txt": index_text.encode(),
        "/a.md": b"# A\n",
        "/c/index.md": b"# C\n",
        "/d.md": b"# D\n",
        "/e.md": b"# E\n",
        "/f": page("F", "<p>f</p>"),
        "/f/index.md": b"# F\n",
        "/g.md": b"# G\n",
        "/g/index.md": b"# G, the directory\n",
    }
    site = Site(files)
    reader = site.reader(profile(markdown_alternate={"mode": "llms_txt"}))
    read = {"/a": "/a.md", "/c/": "/c/index.md", "/d": "/d.md", "/e/": "/e.md"}
    for page_path, source in (read | {"/f": "/f/index.md", "/g": "/g.md"}).items():
        document = await reader.fetch(page_path, deadline=_soon())
        assert (document.id, document.text) == (page_path, files[source].decode())
    assert _reports(reader).counters() == {"markdown_stored": 6, "index_foreign": 4}
    assert site.paths() == [
        "/robots.txt",
        "/llms.txt",
        *("/a.md", "/c/index.md", "/d.md", "/e.md", "/f/index.md", "/g.md"),
    ]
    assert site.requests[1].headers["accept"] == _MARKDOWN_ACCEPT

    missing = Site({path: body for path, body in files.items() if path != "/llms.txt"})
    reader = missing.reader(profile(markdown_alternate={"mode": "llms_txt"}))
    assert (await reader.fetch("/a", deadline=_soon())).text == "# A\n"
    assert (await reader.fetch("/f", deadline=_soon())).text == "f"
    assert _reports(reader).counters() == {
        "markdown_stored": 1,
        "markdown_fallback": 1,
        "index_unread": 1,
    }
    assert missing.paths().count("/llms.txt") == 1 and "/f/index.md" not in missing.paths()

    # An index at another path, and one the origin's rules disallow, which is not asked.
    moved = Site({"/docs/llms.txt": index_text.encode(), **files})
    reader = moved.reader(
        profile(markdown_alternate={"mode": "llms_txt", "index_path": "/docs/llms.txt"})
    )
    assert (await reader.fetch("/e/", deadline=_soon())).text == "# E\n"
    files["/robots.txt"] = b"User-agent: *\nDisallow: /llms.txt\n"
    closed = Site(files)
    reader = closed.reader(profile(markdown_alternate={"mode": "llms_txt"}))
    assert (await reader.fetch("/a", deadline=_soon())).text == "# A\n"
    assert "/llms.txt" not in closed.paths()
    assert _reports(reader).counters() == {"markdown_stored": 1, "index_unread": 1}


async def test_an_index_that_fails_ends_the_turn_only_when_the_origin_asks_for_a_wait() -> None:
    """Fails when an index that answers a 5xx ends the turn although it decides no
    page, instead of being counted unread with each page read by the suffix rule, or
    when an index whose answer asks for a wait does not end the turn."""
    files = {"/a.md": b"# A\n"}
    for status in (500, 502, 503):
        site = Site(files)
        site.answers["/llms.txt"] = [httpx.Response(status)]
        reader = site.reader(profile(markdown_alternate={"mode": "llms_txt"}))
        assert (await reader.fetch("/a", deadline=_soon())).text == "# A\n"
        assert _reports(reader).counters() == {"markdown_stored": 1, "index_unread": 1}
    for answer in (httpx.Response(429), httpx.Response(503, headers={"retry-after": "60"})):
        site = Site(files)
        site.answers["/llms.txt"] = [answer]
        reader = site.reader(profile(markdown_alternate={"mode": "llms_txt"}))
        with pytest.raises(ReaderError, match="^rate_limited$"):
            await reader.fetch("/a", deadline=_soon())


async def test_a_markdown_source_keeps_the_readers_bounds(monkeypatch: pytest.MonkeyPatch) -> None:
    """Fails when a source over `max_page_bytes` is stored, when an index over its bound
    is read past it or not at all, when a page with a query asks for a source, when a
    source the origin's rules disallow is requested, when a source that redirects is
    followed, or when a source's wait or outage does not end the turn as a page's does."""
    site = Site(
        {
            "/guide": page("G", "<p>g</p>"),
            "/guide?view=all": page("G", "<p>g</p>"),
            "/guide.md": b"# Long\n\n" + b"x" * 300,
            "/short": page("S", "<p>s</p>"),
            "/short.md": b"# Short\n",
            "/private": page("P", "<p>p</p>"),
            "/private.md": b"# Private\n",
            "/robots.txt": b"User-agent: *\nDisallow: /private.md\n",
        }
    )
    reader = site.reader(profile(markdown_alternate={"mode": "suffix"}, max_page_bytes=200))
    assert (await reader.fetch("/guide", deadline=_soon())).text == "g"
    assert (await reader.fetch("/guide?view=all", deadline=_soon())).text == "g"
    assert (await reader.fetch("/private", deadline=_soon())).text == "p"
    assert _reports(reader).counters() == {"markdown_fallback": 3}
    assert site.paths() == ["/robots.txt", "/guide.md", "/guide", "/guide?view=all", "/private"]

    site.redirects["/short.md"] = "/guide.md"
    assert (await reader.fetch("/short", deadline=_soon())).text == "s"
    assert site.paths()[-2:] == ["/short.md", "/short"]
    for answer, code in (
        (httpx.Response(429), "rate_limited"),
        (httpx.Response(503), "upstream_unavailable"),
    ):
        site.answers["/short.md"] = [answer]
        with pytest.raises(ReaderError, match=f"^{code}$"):
            await reader.fetch("/short", deadline=_soon())
    # A source's own 500 is its failure, as a page's is: the page is read instead.
    site.answers["/short.md"] = [httpx.Response(500)]
    assert (await reader.fetch("/short", deadline=_soon())).text == "s"

    entries = "".join(f"- [{n}](https://other.example.com/p{n}.md)\n" for n in range(1, 4))
    index_site = Site({"/llms.txt": entries.encode(), "/p1.md": b"# 1\n"})
    monkeypatch.setattr(sitemap, "MAX_INDEX_BYTES", len(entries.splitlines(keepends=True)[0]) + 4)
    reader = index_site.reader(profile(markdown_alternate={"mode": "llms_txt"}))
    assert (await reader.fetch("/p1", deadline=_soon())).text == "# 1\n"
    assert _reports(reader).counters() == {"markdown_stored": 1, "index_foreign": 1}


async def test_a_compressed_markdown_source_or_index_reads_the_page() -> None:
    """Fails when a Markdown source answered compressed fails its page instead of
    leaving it to be read as HTML, when a compressed index fails a page, is read, or is
    not counted unread, or when either body is read at all."""
    site = Site({"/guide": page("G", "<p>g</p>")})
    answer, read = _streamed(
        [b"# G\n"], {"content-type": "text/markdown", "content-encoding": "gzip"}
    )
    site.answers["/guide.md"] = [answer]
    reader = site.reader(_alternates())
    assert (await reader.fetch("/guide", deadline=_soon())).text == "g"
    assert _reports(reader).counters() == {"markdown_fallback": 1} and read == []

    site = Site({"/a.md": b"# A\n", "/b.md": b"# B\n"})
    answer, read = _streamed([b"- [A](/a.md)\n"], {"content-encoding": "gzip"})
    site.answers["/llms.txt"] = [answer]
    reader = site.reader(profile(markdown_alternate={"mode": "llms_txt"}))
    assert (await reader.fetch("/a", deadline=_soon())).text == "# A\n"
    assert (await reader.fetch("/b", deadline=_soon())).text == "# B\n"
    assert _reports(reader).counters() == {"markdown_stored": 2, "index_unread": 1}
    assert site.paths().count("/llms.txt") == 1 and read == []


async def test_a_full_listing_keeps_the_copy_a_page_moved_to_when_its_fetch_fails() -> None:
    """Fails when a full listing reports absent the copy at the path a listed page
    redirects to while that page failed there, when it keeps a copy at a path a listed
    page redirects to that is not found or redirects again, when such a turn asks the
    origin about a copy the sitemap no longer names instead of retiring it, or when a
    profile that follows no redirect says its reader may move a page."""
    site = Site({"/sitemap.xml": urlset("/old", "/older", "/a")})
    site.redirects = {"/old": "/new", "/older": "/deleted", "/a": "/b", "/b": "/c"}
    # `/new` answers no HTML, and `/deleted` is not found.
    site.answers["/new"] = [
        httpx.Response(200, content=b"%PDF-1.7", headers={"content-type": "application/pdf"})
    ]
    loom = _Named()
    loom.copies = dict.fromkeys(("/new", "/deleted", "/b", "/removed"), "2026-01-01")

    report = await _turn(loom, site, profile(follow_redirects="same_origin"))

    assert (report.error, report.listing) == ("", "complete")
    assert sorted(loom.retired) == ["/b", "/deleted", "/removed"] and list(loom.copies) == ["/new"]
    assert (report.counts["absent"], report.counts["failed"]) == (3, 3)
    assert site.paths().count("/new") == 1 and "/removed" not in site.paths()
    for held, moves in ((profile(follow_redirects="same_origin"), True), (profile(), False)):
        reader = site.reader(held)
        assert isinstance(reader, FollowsMoves) and reader.follows_moves() is moves


class _Capped(_Named):
    """`_Named` that holds `cap` copies at most: a put of another document answers
    `over_cap` and stores nothing."""

    def __init__(self, cap: int) -> None:
        super().__init__()
        self.cap = cap

    async def put(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if arguments["document_id"] in self.copies or len(self.copies) < self.cap:
            return await super().put(arguments)
        self._record("put", arguments)
        return {"status": "over_cap", "source_uri": ""}


async def test_a_source_at_its_cap_learns_where_a_page_moved_from_its_answers_alone() -> None:
    """Fails when a turn at its cap reads a listed page without a copy, or its Markdown
    source, to learn where the page lives, when it sends more than one request for a
    page that did not move or two for one that did, when its full listing then retires
    the copy a listed page moved to or keeps a copy the sitemap does not name, one at a
    path that is not found included, or when the questions are not counted."""
    site = Site(
        {
            "/sitemap.xml": urlset("/fresh", "/old", "/lost", "/away", "/plain"),
            "/fresh": page("Fresh", "<h1>Fresh</h1>"),
            "/fresh.md": b"# Fresh\n",
            "/new": page("New", "<h1>New</h1>"),
            "/new.md": b"# New\n",
            "/plain": page("Plain", "<h1>Plain</h1>"),
            "/plain.md": b"# Plain\n",
        }
    )
    site.redirects = {"/old": "/new", "/lost": "/missing", "/away": "https://other.example.com/"}
    loom = _Capped(3)
    loom.copies = dict.fromkeys(("/new", "/missing", "/removed"), "2026-01-01")
    held = profile(markdown_alternate={"mode": "suffix"}, follow_redirects="same_origin")

    report = await _turn(loom, site, held)

    assert (report.error, report.listing) == ("", "complete")
    assert sorted(loom.retired) == ["/missing", "/removed"] and list(loom.copies) == ["/new"]
    assert [put["document_id"] for put in loom.sent("put")] == ["/fresh"]
    asked = ["/old", "/new", "/lost", "/missing", "/away", "/plain"]
    assert site.paths() == ["/robots.txt", "/sitemap.xml", "/fresh.md", *asked]
    assert {request.headers["accept"] for request in site.requests[3:]} == {
        "text/html, application/xml, text/xml, text/plain"
    }
    assert report.counts["over_cap"] == 5 and report.counts["absent"] == 2
    assert report.reader_stats == {
        "markdown_stored": 1,
        "redirects_followed": 2,
        "redirects_refused_other_origin": 1,
        "moves_checked": 4,
    }


async def test_a_failure_that_hides_no_move_keeps_the_absence_check() -> None:
    """Fails when a listed page that fails without a redirect, as a PDF or a dead link
    does, makes a full listing ask the origin about each copy the sitemap does not name,
    and so keeps the copy of a page that left the sitemap but still answers."""
    site = Site(
        {
            "/sitemap.xml": urlset("/guide", "/manual.pdf", "/dead"),
            "/guide": page("Guide", "<h1>Guide</h1>"),
            "/delisted": page("Delisted", "<h1>Delisted</h1>"),
        }
    )
    site.answers["/manual.pdf"] = [
        httpx.Response(200, content=b"%PDF-1.7", headers={"content-type": "application/pdf"})
    ]
    loom = _Named()
    loom.copies = {"/delisted": "2026-01-01"}

    report = await _turn(loom, site, profile(follow_redirects="same_origin"))

    assert (report.error, report.listing) == ("", "complete")
    assert (report.counts["failed"], report.counts["absent"]) == (2, 1)
    assert loom.retired == ["/delisted"] and "/delisted" not in site.paths()


@pytest.mark.parametrize(
    ("cap", "listing", "kept", "stats"),
    [
        (1, "complete", ["/delisted"], {"moves_checked": 1}),
        (10, "partial", ["/delisted", "/fresh"], {}),
    ],
)
async def test_a_request_the_turns_deadline_cuts_ends_the_turn_without_an_error(
    cap: int, listing: str, kept: list[str], stats: dict[str, int]
) -> None:
    """Fails when a request to an origin that hangs past the turn's deadline, after the
    turn committed its first page, fails the turn, which then waits out a back-off and
    leaves the source's copies unverified. A page's fetch cut there ends the turn
    `partial`, to go on from the cursor. A question where a page lives, at the source's
    cap, ends it `complete` with no copy retired and says the absence check was cut, so
    the source waits its interval instead of asking the same questions at once."""
    site = Site(
        {
            "/sitemap.xml": index("/first.xml", "/second.xml"),
            "/first.xml": urlset("/fresh"),
            "/second.xml": urlset("/slow", "/later"),
            "/fresh": page("Fresh", "<h1>Fresh</h1>"),
        }
    )
    site.hangs = {"/slow"}
    loom = _Capped(cap)
    loom.copies = {"/delisted": "2026-01-01"}
    loom.turn_ends_in_s = 31  # the engine keeps 30 s for its last commit: 1 s to read

    report = await _turn(loom, site, profile(follow_redirects="same_origin"))

    assert (report.outcome, report.error, report.listing) == ("done", "", listing)
    assert site.paths() == [
        "/robots.txt",
        "/sitemap.xml",
        "/first.xml",
        "/fresh",
        "/second.xml",
        "/slow",
    ]
    assert loom.retired == [] and sorted(loom.copies) == kept
    assert report.counts["absent"] == 0 and report.reader_stats == stats
    assert loom.sent("commit")[-1].get("absence_cut", False) is (listing == "complete")


async def test_a_first_request_the_turns_deadline_cuts_fails_the_turn() -> None:
    """Fails when a turn whose first page request hangs past the deadline, before any
    commit of the turn, ends without `timeout`: the source would be due again at once,
    be cut at the same request each turn and never back off."""
    site = Site({"/sitemap.xml": urlset("/slow", "/later")})
    site.hangs = {"/slow"}
    loom = _Held()
    loom.turn_ends_in_s = 31

    report = await _turn(loom, site)

    assert (report.outcome, report.error, report.listing) == ("done", "timeout", "partial")
    assert site.paths() == ["/robots.txt", "/sitemap.xml", "/slow"]


async def test_a_profile_without_the_options_sends_the_page_headers() -> None:
    """Fails when a request of a profile that sets none of the options sends any header
    but the origin's name as `Host`, the reader's `User-Agent`, `Accept: text/html,
    application/xml, text/xml, text/plain` and `Accept-Encoding: identity`, or when the
    reader reports an option set or counts anything."""
    site = _guide(2)
    reader = site.reader()
    await _pages(reader)
    await reader.fetch("/guide/page-1", deadline=_soon())
    for request in site.requests:
        assert dict(request.headers) == {
            "host": "docs.example.com",
            "user-agent": AGENT,
            "accept": "text/html, application/xml, text/xml, text/plain",
            "accept-encoding": "identity",
        }
    assert site.paths() == ["/robots.txt", "/sitemap.xml", "/guide/page-1"]
    assert _reports(reader).options() == {
        "sitemap_path": "/sitemap.xml",
        "max_pages": 1000,
        "delay_ms": 200,
        "path_tag_segments": 0,
        "follow_redirects": "never",
        "markdown_alternate": None,
        "drop_leading_blockquote_prefix": False,
    }
    assert _reports(reader).counters() == {}


def test_the_options_are_reported_without_their_long_or_private_parts() -> None:
    """Fails when the reported options name the leading-note prefix, a prefix list, an
    index path the profile does not read, or a text over what a commit takes."""
    held = profile(
        markdown_alternate={"mode": "suffix"},
        follow_redirects="same_origin",
        drop_leading_blockquote_prefix="Internal note:",
        include_prefixes=["/docs/"],
        sitemap_path="/" + "s" * 250 + ".xml",
    )
    options = _reports(Site({}).reader(held)).options()
    assert options == {
        "max_pages": 1000,
        "delay_ms": 200,
        "path_tag_segments": 0,
        "follow_redirects": "same_origin",
        "markdown_alternate": {"mode": "suffix", "suffix": ".md", "root_document": "index.md"},
        "drop_leading_blockquote_prefix": True,
    }
    assert "Internal note:" not in json.dumps(options)
    indexed = profile(markdown_alternate={"mode": "llms_txt", "index_path": "/docs/llms.txt"})
    assert _reports(Site({}).reader(indexed)).options()["markdown_alternate"] == {
        "mode": "llms_txt",
        "suffix": ".md",
        "root_document": "index.md",
        "index_path": "/docs/llms.txt",
    }


def test_a_profile_refuses_an_option_outside_its_values() -> None:
    """Fails when a profile is admitted with a redirect rule other than the two, a
    leading-note prefix over 100 characters, empty or without a Markdown source, a
    Markdown source without its mode or with a key it does not name, a suffix without
    its dot, a root document that could name another directory, or an index path that
    is no path at the origin."""
    for keys in (
        {"follow_redirects": "always"},
        {"follow_redirects": None},
        {"drop_leading_blockquote_prefix": "x" * 101, "markdown_alternate": {"mode": "suffix"}},
        {"drop_leading_blockquote_prefix": "", "markdown_alternate": {"mode": "suffix"}},
        {"drop_leading_blockquote_prefix": "x"},
        {"markdown_alternate": {}},
        {"markdown_alternate": {"mode": "suffix", "follow": True}},
        {"markdown_alternate": {"mode": "html"}},
        {"markdown_alternate": {"mode": "suffix", "suffix": "md"}},
        {"markdown_alternate": {"mode": "suffix", "suffix": ".MD"}},
        {"markdown_alternate": {"mode": "suffix", "root_document": ".."}},
        {"markdown_alternate": {"mode": "suffix", "root_document": "a/index.md"}},
        {"markdown_alternate": {"mode": "llms_txt", "index_path": "llms.txt"}},
        {
            "markdown_alternate": {
                "mode": "llms_txt",
                "index_path": "https://other.example.com/llms.txt",
            }
        },
        {"markdown_alternate": "suffix"},
    ):
        with pytest.raises(ValueError):
            Site({}).site(profile(**keys))
    longest = profile(
        drop_leading_blockquote_prefix="x" * 100, markdown_alternate={"mode": "suffix"}
    )
    assert isinstance(Site({}).site(longest), SitemapSite)
