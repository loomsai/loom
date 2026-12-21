"""A scripted origin for the tests of the sitemap reader. It is the reader's transport,
its resolver and its sleep, so no test sends a request over the network or waits out a
`delay_ms`. A path in `hangs` holds its request until the reader's deadline on the
running loop's clock: the deadline tests, which set `turn_ends_in_s = 31`, each wait
that one second in real time, and the pages read before the one that hangs must be
done within it."""

from __future__ import annotations

import asyncio
import ipaddress
import json
from typing import Any

import httpx
from loom_source_worker.readers.sitemap import SitemapSite
from loom_source_worker.service_backend import Profile, parse_profile
from loom_source_worker.sync_binding import SyncBinding
from loom_source_worker.sync_types import SourceReader

ORIGIN = "https://docs.example.com"
# The address the origin's name resolves to: a public one that no test connects to.
PIN = ipaddress.IPv6Address("2600::10")
BINDING = SyncBinding(
    org="acme",
    namespace="team",
    name="docs",
    source_id="source-1",
    reader="sitemap",
    profile_digest="d" * 64,
    ref="docs",
    generation=1,
    selection="listed",
    changed_since=False,
    items=("site",),
)
_NAMESPACE = 'xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"'


def _loc(entry: str) -> str:
    """An entry's `<loc>`: a path is on the origin, anything else is written as given."""
    return f"<loc>{ORIGIN + entry if entry.startswith('/') else entry}</loc>"


def urlset(*entries: str | tuple[str, str]) -> bytes:
    """A sitemap of pages, each a path or a (path, lastmod) pair."""
    urls = [
        f"<url>{_loc(entry)}</url>"
        if isinstance(entry, str)
        else f"<url>{_loc(entry[0])}<lastmod>{entry[1]}</lastmod></url>"
        for entry in entries
    ]
    head = f'<?xml version="1.0" encoding="UTF-8"?><urlset {_NAMESPACE}>'
    return (head + "".join(urls) + "</urlset>").encode()


def index(*entries: str) -> bytes:
    """A sitemap index of files."""
    files = "".join(f"<sitemap>{_loc(entry)}</sitemap>" for entry in entries)
    return f'<?xml version="1.0"?><sitemapindex {_NAMESPACE}>{files}</sitemapindex>'.encode()


def page(title: str, body: str) -> bytes:
    return (
        f"<!DOCTYPE html><html><head><title>{title}</title></head>"
        f"<body><nav>Site menu</nav><main>{body}</main></body></html>"
    ).encode()


def profile(**keys: Any) -> Profile:
    """A sitemap profile of the origin, with `keys` over its two bounds."""
    document = {
        "reader": "sitemap",
        "origin": ORIGIN,
        "max_pages": 1000,
        "max_page_bytes": 100_000,
        **keys,
    }
    return parse_profile(json.dumps(document).encode())


class Site(httpx.AsyncBaseTransport):
    """The origin: its files by path. A path without a file answers 404. A file ending
    in `.md` or `.markdown` is Markdown, `.xml` XML, `.txt` plain text and any other
    HTML."""

    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = dict(files)
        # Answers a path gives before its file, first in first out.
        self.answers: dict[str, list[httpx.Response]] = {}
        # The paths that answer a 301 to a location, on every request.
        self.redirects: dict[str, str] = {}
        # The paths whose request never answers, as an origin that hangs.
        self.hangs: set[str] = set()
        # Whether the origin answers 404 for every path, as a host that lost the site.
        self.lost = False
        # Whether a connection to the origin fails.
        self.down = False
        self.requests: list[httpx.Request] = []
        self.resolved: list[str] = []
        self.waits: list[float] = []
        self._inside = self.most_inside = 0

    def paths(self) -> list[str]:
        """The path of every request, in order."""
        return [request.url.raw_path.decode() for request in self.requests]

    async def resolve(self, host: str) -> ipaddress.IPv6Address:
        self.resolved.append(host)
        return PIN

    async def sleep(self, seconds: float) -> None:
        self.waits.append(seconds)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self._inside += 1
        self.most_inside = max(self.most_inside, self._inside)
        try:
            await asyncio.sleep(0)  # a second request, if one was started, enters now
            if self.down:
                raise httpx.ConnectError("connection refused")
            path = request.url.raw_path.decode()
            if path in self.hangs:
                await asyncio.Event().wait()
            if self.answers.get(path):
                return self.answers[path].pop(0)
            if path in self.redirects:
                return httpx.Response(301, headers={"location": self.redirects[path]})
            if self.lost or path not in self.files:
                return httpx.Response(404, text="not found")
            kind = "text/html; charset=utf-8"
            if path.endswith(".xml"):
                kind = "application/xml"
            elif path.endswith(".txt"):
                kind = "text/plain"
            elif path.endswith((".md", ".markdown")):
                kind = "text/markdown; charset=utf-8"
            return httpx.Response(200, content=self.files[path], headers={"content-type": kind})
        finally:
            self._inside -= 1

    def site(self, held: Profile | None = None, **options: Any) -> SitemapSite:
        """The reader class of `held`, a plain profile when none is given, over this origin."""
        return SitemapSite(
            held or profile(),
            **{"transport": self, "resolve": self.resolve, "sleep": self.sleep, **options},
        )

    def reader(self, held: Profile | None = None, **options: Any) -> SourceReader:
        """One turn's reader."""
        return self.site(held, **options).reader(BINDING)
