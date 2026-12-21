"""A document worker run as a service syncs a source of a shared namespace, against
ClickHouse and a running server: the worker package's loop claims the source with a
service account's token at `POST /v1/{op}`, reads the reader built from the profile
the source was approved on, and uploads what it serves. One test reads a scripted
reader, one reads a static site on this machine through the sitemap reader, and one
reads a table of this run's ClickHouse through the table reader.

The tests import the worker package, which is installed beside the server:
`uv pip install --python .venv/bin/python --no-deps -e ./source_worker`."""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import secrets
import socket
import threading
from collections.abc import AsyncIterator
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest
from loom_source_worker._startup import read_token
from loom_source_worker.loom_client import HttpLoom
from loom_source_worker.readers.sitemap import SitemapSite
from loom_source_worker.service_backend import Profile, ServiceBackend, parse_profile
from loom_source_worker.sync import SyncLimits, TurnReport, run_turn
from loom_source_worker.sync_binding import SyncBinding
from loom_source_worker.sync_main import serve
from loom_source_worker.sync_types import Listed, Page, SourceReader, SyncDocument

from tests.integration._resources import ch_target, unique_org
from tests.integration.test_source_worker_turn_ch import HOST, _post

SERVICE = "sa:docs-sync"
DOCS = "team-docs"
NAME = "handbook"
QUERY = "quillfen lock dusk bell"
_PAGES = {
    "harbour": "# Harbour rules\n\nThe quillfen lock is closed to barges after the dusk bell.",
    "tides": "# Tide tables\n\nThe marrowgate sluice opens two hours before the spring tide.",
}


class _Site:
    """A reader class: it serves the pages its profile names, whose text the test edits
    between turns. A page's revision is its text's length and first word."""

    budgeted = True

    def __init__(self, profile: Profile) -> None:
        self.pages: dict[str, str] = dict(profile.config["pages"])

    def reader(self, binding: SyncBinding) -> SourceReader:
        return self

    def _revision(self, page: str) -> str:
        return f"{len(self.pages[page])}-{self.pages[page].split()[1]}"

    async def list_since(
        self, checkpoint: str | None, *, full: bool, deadline: float
    ) -> AsyncIterator[Page]:
        items = [Listed(page, self._revision(page), "", page, "") for page in sorted(self.pages)]
        yield Page(items, [], "end", True)

    async def fetch(self, document_id: str, *, deadline: float) -> SyncDocument:
        return SyncDocument(
            id=document_id,
            title=self.pages[document_id].splitlines()[0].removeprefix("# "),
            text=self.pages[document_id],
            link=f"https://docs.example.test/{document_id}",
            revision=self._revision(document_id),
            modified_at="",
        )

    async def removed(
        self, document_id: str, *, deadline: float
    ) -> Literal["gone", "present", "unknown"]:
        return "unknown"


async def _until_idle(loom: HttpLoom, backend: ServiceBackend) -> None:
    """The service's loop, until a claim finds nothing due."""

    async def idle(stop: asyncio.Event, seconds: float) -> None:
        stop.set()

    await serve(
        loom,
        backend,
        readers=backend.readers,
        digests=backend.digests,
        limits=SyncLimits(),
        poll_seconds=60,
        stop=asyncio.Event(),
        wait=idle,
    )


async def test_a_service_workers_documents_reach_a_shared_namespace(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    tmp_path: Path,
) -> None:
    """Fails when the loop does not upload what the reader serves through the HTTP ops,
    when a reader of the shared namespace does not find the copy or is not shown who
    uploaded it, when a second full turn uploads an unchanged page again, or when a
    page the site dropped keeps its copy."""
    base = control_plane_url
    org = worker_source_org(unique_org("service-turn"))
    profile = parse_profile(json.dumps({"reader": "pages", "pages": _PAGES}).encode())
    built: list[_Site] = []

    def pages(held: Profile) -> _Site:
        built.append(_Site(held))
        return built[-1]

    backend = ServiceBackend([profile], {"pages": pages})
    administrator = mint_test_token(org=org, namespaces=[DOCS], roles=["admin"], subject=HOST)
    made = _post(
        base,
        administrator,
        "knowledge.source.worker_assign",
        {
            "org": org,
            "namespace": DOCS,
            "name": NAME,
            "worker_subject": SERVICE,
            "reader": "pages",
            "ref": "docs",
            "generation": 1,
            "profile_digest": profile.digest,
            "selection": "listed",
            "items": [{"id": "site"}],
        },
    )
    assert made.status_code == 200 and made.json()["created"], made.text[:300]
    token = tmp_path / "loom-token"
    token.write_text(mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject=SERVICE))
    token.chmod(0o400)
    loom = HttpLoom(origin=base, org=org, token=partial(read_token, token))
    reader = mint_test_token(org=org, namespaces=[DOCS], roles=["viewer"], subject="vera")

    def shown() -> dict[str, Any]:
        listed = _post(base, reader, "knowledge.source.list", {"org": org, "namespace": DOCS})
        assert listed.status_code == 200, listed.text[:300]
        (source,) = listed.json()["sources"]
        return dict(source["sync"])

    def hits() -> dict[str, dict[str, Any]]:
        """What a reader of the namespace finds, by the page's id at the site."""
        search = {"org": org, "namespace": DOCS, "query": QUERY, "top_k": 5}
        found = _post(base, reader, "knowledge.search", search)
        assert found.status_code == 200, found.text[:300]
        return {
            hit["synced_from"]["document_id"]: hit
            for hit in found.json()["results"]
            if hit.get("synced_from")
        }

    try:
        await _until_idle(loom, backend)
        sync = shown()
        assert (sync["status"], sync["documents_seen"], sync["changed"]) == ("ok", 2, 2)
        found = hits()
        assert set(found) == {"harbour", "tides"}
        hit = found["harbour"]
        assert hit["source_class"] == "imported"
        assert (hit["title"], hit["source_link"]) == (
            "Harbour rules",
            "https://docs.example.test/harbour",
        )
        assert hit["synced_from"] == {
            "name": NAME,
            "kind": "pages",
            "document_id": "harbour",
            "synced_at": sync["verified_at"],
            "uploaded_by": SERVICE,
        }

        # The site edits one page and drops the other; a requested full turn uploads
        # the one and retires the other's copy.
        (site,) = built
        site.pages = {"harbour": _PAGES["harbour"] + "\n\nThe quillfen lock opens at dawn."}
        writer = mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject="wes")
        asked = _post(
            base,
            writer,
            "knowledge.source.sync_now",
            {"org": org, "namespace": DOCS, "name": NAME, "full": True},
        )
        assert asked.status_code == 200, asked.text[:300]
        await _until_idle(loom, backend)
        sync = shown()
        assert (sync["status"], sync["documents_seen"]) == ("ok", 1)
        assert (sync["changed"], sync["removed"]) == (1, 1)
        assert set(hits()) == {"harbour"}
    finally:
        await loom.aclose()


async def _until_listed(loom: HttpLoom, backend: ServiceBackend) -> TurnReport:
    """The source's turns, one after another, until one completes its listing: that
    turn's report. A turn the server paced is followed after the wait it asked."""
    for _ in range(12):
        report = await run_turn(
            loom,
            backend,
            readers=backend.readers,
            digests=backend.digests,
            limits=SyncLimits(),
            now=asyncio.get_running_loop().time,
        )
        assert (report.outcome, report.error) == ("done", ""), report
        if report.listing == "complete":
            return report
        await asyncio.sleep(report.retry_after_s)
    raise AssertionError("no turn completed the listing")


async def test_a_listing_that_loses_half_its_items_retires_nothing_until_accepted(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    tmp_path: Path,
) -> None:
    """Fails when a turn whose complete listing lacks 50 of the source's 100 copies
    retires one of them before the subject that assigned the source accepts the loss,
    when the held source stops uploading, loses its `ok` status or is not shown as
    held, when a writer who did not assign the source accepts, when a later full turn
    retires without an acceptance, or when the accepted turn retires anything but the
    50 documents the listing lacks."""
    base = control_plane_url
    org = worker_source_org(unique_org("service-held"))
    pages = {
        f"page-{n:03d}": f"# Ledger {n:03d}\n\nEntry {n:03d} of the tally." for n in range(100)
    }
    kept, lost = sorted(pages)[:50], sorted(pages)[50:]
    profile = parse_profile(json.dumps({"reader": "pages", "pages": pages}).encode())
    built: list[_Site] = []

    def reader(held: Profile) -> _Site:
        built.append(_Site(held))
        return built[-1]

    backend = ServiceBackend([profile], {"pages": reader})
    registrant = mint_test_token(org=org, namespaces=[DOCS], roles=["admin"], subject=HOST)
    source = {"org": org, "namespace": DOCS, "name": NAME}
    made = _post(
        base,
        registrant,
        "knowledge.source.worker_assign",
        {
            **source,
            "worker_subject": SERVICE,
            "reader": "pages",
            "ref": "docs",
            "generation": 1,
            "profile_digest": profile.digest,
            "selection": "listed",
            "items": [{"id": "site"}],
        },
    )
    assert made.status_code == 200 and made.json()["created"], made.text[:300]
    token = tmp_path / "loom-token"
    token.write_text(mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject=SERVICE))
    token.chmod(0o400)
    loom = HttpLoom(origin=base, org=org, token=partial(read_token, token))
    viewer = mint_test_token(org=org, namespaces=[DOCS], roles=["viewer"], subject="vera")
    writer = mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject="wes")

    def shown() -> dict[str, Any]:
        listed = _post(base, viewer, "knowledge.source.list", {"org": org, "namespace": DOCS})
        assert listed.status_code == 200, listed.text[:300]
        (entry,) = listed.json()["sources"]
        return dict(entry["sync"], uri_prefix=entry["uri_prefix"])

    def copies() -> list[str]:
        """The page ids of the source's live copies, as a reader of the namespace lists them."""
        scope = {"org": org, "namespace": DOCS, "uri_prefix": [shown()["uri_prefix"]], "limit": 500}
        listed = _post(base, viewer, "knowledge.list", scope)
        assert listed.status_code == 200, listed.text[:300]
        return sorted(row["source_link"].rsplit("/", 1)[1] for row in listed.json()["rows"])

    def asks(token: str, **request: Any) -> httpx.Response:
        return _post(base, token, "knowledge.source.sync_now", {**source, **request})

    try:
        first = await _until_listed(loom, backend)
        assert first.counts["absent"] == 0 and copies() == sorted(pages)
        verified = shown()["verified_at"]

        # The site loses half of its pages and edits one it keeps.
        (site,) = built
        site.pages = {page: pages[page] for page in kept}
        site.pages[kept[0]] += "\n\nCarried forward."
        assert asks(writer, full=True).status_code == 200
        held = await _until_listed(loom, backend)
        assert (held.counts["absent"], held.counts["uploaded"], held.retired) == (50, 1, 0)
        assert copies() == sorted(pages)
        sync = shown()
        assert (sync["status"], sync["reason"], sync["changed"]) == ("ok", "", 1)
        assert (sync["absent_held"], sync["copies"], sync["removed"]) == (50, 100, 0)
        assert sync["verified_at"] >= verified and sync["last_full_at"] == sync["verified_at"]

        # Only the subject that assigned the source accepts; another full turn holds again.
        refused = asks(writer, accept_absent=True)
        assert refused.status_code == 403, refused.text[:300]
        assert refused.json()["detail"]["code"] == "SOURCE_MANAGED_BY_REGISTRANT"
        assert asks(writer, full=True).status_code == 200
        again = await _until_listed(loom, backend)
        assert (again.counts["absent"], again.retired) == (50, 0)
        assert copies() == sorted(pages) and shown()["absent_held"] == 50

        assert asks(registrant, accept_absent=True).status_code == 200
        accepted = await _until_listed(loom, backend)
        assert (accepted.counts["absent"], accepted.retired) == (50, 50)
        assert copies() == kept and set(copies()).isdisjoint(lost)
        sync = shown()
        assert (sync["status"], sync["requested_at"]) == ("ok", "")
        assert (sync["absent_held"], sync["copies"], sync["removed"]) == (0, 0, 50)
    finally:
        await loom.aclose()


ORIGIN = "https://docs.example.com"
# The address the origin's name resolves to in the test: a public one nothing connects to.
_PINNED = ipaddress.IPv6Address("2600::10")
_FIRST = ("quill", "marrow", "tessel", "bramble", "cinder", "dapple")
_SECOND = ("fen", "gate", "wick", "holt", "mere")
# One made-up word a page: what a search for that page asks.
_WORDS = [first + second for first in _FIRST for second in _SECOND]


class _Quiet(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass


class _StaticSite:
    """A site of static files in a directory, served over HTTP on this machine: 30
    pages under `/guide/`, a draft `robots.txt` disallows, and the sitemap that names
    them all."""

    def __init__(self, root: Path) -> None:
        self.root = root
        (root / "guide").mkdir(parents=True)
        (root / "drafts").mkdir()
        self.lastmod = dict.fromkeys(_WORDS, "2026-01-05")
        for word in _WORDS:
            self.write(word, f"The {word} valve is checked before each shift.")
        (root / "drafts" / "plan.html").write_text(self._html("Draft plan", "Not published."))
        (root / "robots.txt").write_text("User-agent: *\nDisallow: /drafts/\n")
        self.publish()
        self._server = ThreadingHTTPServer(("127.0.0.1", 0), partial(_Quiet, directory=str(root)))
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    @staticmethod
    def _html(title: str, text: str) -> str:
        return (
            f"<!DOCTYPE html><html><head><title>{title}</title></head><body>"
            f"<nav><a href='/'>Every guide</a></nav><main><h1>{title}</h1><p>{text}</p></main>"
            "<footer>Site footer</footer></body></html>"
        )

    def write(self, word: str, text: str) -> None:
        (self.root / "guide" / f"{word}.html").write_text(self._html(f"The {word} guide", text))

    def publish(self) -> None:
        """Write the sitemap of the pages the site has now."""
        urls = [
            f"<url><loc>{ORIGIN}/guide/{word}.html</loc><lastmod>{day}</lastmod></url>"
            for word, day in self.lastmod.items()
        ]
        urls.append(f"<url><loc>{ORIGIN}/drafts/plan.html</loc></url>")
        (self.root / "sitemap.xml").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
            + "".join(urls)
            + "</urlset>"
        )

    def close(self) -> None:
        self._server.shutdown()
        self._server.server_close()


class _ToThisMachine(httpx.AsyncBaseTransport):
    """The reader's transport in the test: it carries each request to the static
    site's port. The reader's rules are unchanged: every request it sends is https,
    to the one address its resolver answered, under the origin's name."""

    def __init__(self, port: int) -> None:
        self._port = port
        self._inner = httpx.AsyncHTTPTransport()
        self.paths: list[str] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        assert (url.scheme, url.host, url.port) == ("https", str(_PINNED), None)
        assert request.headers["host"] == "docs.example.com"
        assert request.extensions["sni_hostname"] == "docs.example.com"
        self.paths.append(url.raw_path.decode())
        carried = httpx.Request(
            request.method,
            url.copy_with(scheme="http", host="127.0.0.1", port=self._port),
            headers={name: value for name, value in request.headers.items() if name != "host"},
            extensions={"timeout": request.extensions["timeout"]},
        )
        return await self._inner.handle_async_request(carried)

    async def aclose(self) -> None:
        await self._inner.aclose()


async def test_a_static_site_is_imported_edited_and_retired(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    tmp_path: Path,
) -> None:
    """Fails when the sitemap reader does not import each of a site's 30 pages as a
    searchable copy with its title and address, imports a page `robots.txt`
    disallows, requests an unchanged page again, does not upload the one page that
    was edited, or keeps the copy of the one page the site deleted."""
    base = control_plane_url
    org = worker_source_org(unique_org("sitemap-turn"))
    site = _StaticSite(tmp_path / "site")
    carried = _ToThisMachine(site.port)
    waits: list[float] = []

    async def resolve(host: str) -> ipaddress.IPv6Address:
        assert host == "docs.example.com"
        return _PINNED

    async def wait(seconds: float) -> None:
        waits.append(seconds)

    document = {"reader": "sitemap", "origin": ORIGIN, "max_pages": 100, "max_page_bytes": 200_000}
    profile = parse_profile(json.dumps(document).encode())
    backend = ServiceBackend(
        [profile],
        {"sitemap": partial(SitemapSite, transport=carried, resolve=resolve, sleep=wait)},
    )
    administrator = mint_test_token(org=org, namespaces=[DOCS], roles=["admin"], subject=HOST)
    made = _post(
        base,
        administrator,
        "knowledge.source.worker_assign",
        {
            "org": org,
            "namespace": DOCS,
            "name": NAME,
            "worker_subject": SERVICE,
            "reader": "sitemap",
            "ref": "docs",
            "generation": 1,
            "profile_digest": profile.digest,
            "selection": "listed",
            "items": [{"id": ORIGIN}],
        },
    )
    assert made.status_code == 200 and made.json()["created"], made.text[:300]
    token = tmp_path / "loom-token"
    token.write_text(mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject=SERVICE))
    token.chmod(0o400)
    loom = HttpLoom(origin=base, org=org, token=partial(read_token, token))
    reader = mint_test_token(org=org, namespaces=[DOCS], roles=["viewer"], subject="vera")

    def shown() -> dict[str, Any]:
        listed = _post(base, reader, "knowledge.source.list", {"org": org, "namespace": DOCS})
        assert listed.status_code == 200, listed.text[:300]
        (source,) = listed.json()["sources"]
        return dict(source["sync"])

    def hits(query: str) -> dict[str, dict[str, Any]]:
        """What a reader of the namespace finds for `query`, by the page's path."""
        search = {"org": org, "namespace": DOCS, "query": query, "top_k": 5}
        found = _post(base, reader, "knowledge.search", search)
        assert found.status_code == 200, found.text[:300]
        return {
            hit["synced_from"]["document_id"]: hit
            for hit in found.json()["results"]
            if hit.get("synced_from")
        }

    try:
        await _until_idle(loom, backend)
        sync = shown()
        assert (sync["status"], sync["documents_seen"], sync["changed"]) == ("ok", 30, 30)
        assert sorted(carried.paths) == sorted(
            ["/robots.txt", "/sitemap.xml", *(f"/guide/{word}.html" for word in _WORDS)]
        )
        # Every request after the turn's first waited the profile's delay.
        assert waits == [0.2] * (len(carried.paths) - 1)
        hit = hits("quillfen valve")["/guide/quillfen.html"]
        assert hit["source_class"] == "imported"
        assert (hit["title"], hit["source_link"]) == (
            "The quillfen guide",
            ORIGIN + "/guide/quillfen.html",
        )
        assert hit["synced_from"] == {
            "name": NAME,
            "kind": "sitemap",
            "document_id": "/guide/quillfen.html",
            "synced_at": sync["verified_at"],
            "uploaded_by": SERVICE,
        }
        assert "/guide/cindermere.html" in hits("cindermere valve")

        # The site edits one page and deletes another; a requested full turn reads
        # the one, uploads it and retires the other's copy.
        site.write("quillfen", "The quillfen valve is checked after the thornwick alarm.")
        site.lastmod["quillfen"] = "2026-02-01"
        (site.root / "guide" / "cindermere.html").unlink()
        del site.lastmod["cindermere"]
        site.publish()
        del carried.paths[:]
        writer = mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject="wes")
        asked = _post(
            base,
            writer,
            "knowledge.source.sync_now",
            {"org": org, "namespace": DOCS, "name": NAME, "full": True},
        )
        assert asked.status_code == 200, asked.text[:300]
        await _until_idle(loom, backend)
        sync = shown()
        assert (sync["status"], sync["documents_seen"]) == ("ok", 29)
        assert (sync["changed"], sync["removed"]) == (1, 1)
        assert carried.paths == ["/robots.txt", "/sitemap.xml", "/guide/quillfen.html"]
        assert "/guide/quillfen.html" in hits("thornwick alarm")
        assert "/guide/cindermere.html" not in hits("cindermere valve")
    finally:
        await loom.aclose()
        await carried.aclose()
        site.close()


REPOSITORY = "acme/widgets"
# The table's columns. The time a row was written is `at`, the name the listing gives
# its own cursor column: a statement that read a column by its bare name would compare
# its alias, and fail.
_RECORDS = """CREATE TABLE {table} (
    item_id String, repository String, title String, body String, link String,
    tags Array(String), updated_at DateTime64(3, 'UTC'), at DateTime64(3, 'UTC'),
    content_sha256 String, is_private UInt8, deleted UInt8, fresh_until DateTime64(3, 'UTC')
) ENGINE = ReplacingMergeTree(at) ORDER BY (repository, item_id)"""
_RECORD_COLUMNS = [
    "item_id",
    "repository",
    "title",
    "body",
    "link",
    "tags",
    "updated_at",
    "at",
    "content_sha256",
    "is_private",
    "deleted",
    "fresh_until",
]


class _Records:
    """A team's own table of records on this run's ClickHouse, and the user its
    reader signs in as: read-only, with `SELECT` on the one table."""

    def __init__(self, client: Any, directory: Path) -> None:
        target = ch_target()
        address = ipaddress.ip_address(socket.gethostbyname(target["host"]))
        if not address.is_loopback or target["secure"]:
            pytest.skip("the table reader asks plain HTTP only at a loopback address")
        self.client = client
        suffix = secrets.token_hex(4)
        self.database, self.user = f"it_records_{suffix}", f"it_records_reader_{suffix}"
        self.table = f"`{self.database}`.`records`"
        password = secrets.token_hex(16)
        self.password_file = directory / "table-password"
        self.password_file.write_text(password)
        self.password_file.chmod(0o400)
        self.origin = f"http://{address}:{target['port']}"
        client.command(f"CREATE DATABASE `{self.database}`")
        client.command(_RECORDS.format(table=self.table))
        # Password syntax needs a literal; this locally generated hash is hex only.
        hashed = hashlib.sha256(password.encode()).hexdigest()
        client.command(
            f"CREATE USER `{self.user}` IDENTIFIED WITH sha256_hash BY '{hashed}' "
            "SETTINGS readonly = 2"
        )
        client.command(f"GRANT SELECT ON {self.table} TO `{self.user}`")

    def write(
        self,
        number: int,
        text: str,
        *,
        minute: int,
        repository: str = REPOSITORY,
        private: int = 0,
        deleted: int = 0,
    ) -> None:
        """Write a version of record `number`, changed `minute` minutes into the day."""
        row = [
            f"{repository}#{number}",
            repository,
            f"Record {number}",
            text,
            f"https://tracker.example.test/{repository}/records/{number}",
            ["bug", "state:open", "source:spoofed"],
            f"2026-01-0{1 + number % 9} 08:00:00.000",
            f"2026-02-01 {minute // 60:02}:{minute % 60:02}:00.000",
            hashlib.sha256(text.encode()).hexdigest(),
            private,
            deleted,
            "2099-01-01 00:00:00.000",
        ]
        self.client.insert(
            "records",
            [row],
            column_names=_RECORD_COLUMNS,
            database=self.database,
            settings={"async_insert": 0},
        )

    def profile(self) -> dict[str, Any]:
        return {
            "reader": "table",
            "origin": self.origin,
            "database": self.database,
            "table": "records",
            "final": True,
            "user": self.user,
            "password_file": str(self.password_file),
            "namespaces": [DOCS],
            "items": [REPOSITORY],
            "columns": {
                "id": "item_id",
                "title": "title",
                "body": "body",
                "link": "link",
                "updated_at": "at",
                "date": "updated_at",
                "revision": "content_sha256",
                "tags": "tags",
                "deleted": "deleted",
                "private": "is_private",
                "fresh_until": "fresh_until",
                "container": "repository",
            },
            "allow_private_address": True,
        }

    def drop(self) -> None:
        self.client.command(f"DROP USER IF EXISTS `{self.user}`")
        self.client.command(f"DROP DATABASE IF EXISTS `{self.database}`")


async def test_a_table_of_records_is_imported_edited_and_retired(
    control_plane_url: str,
    mint_test_token: Any,
    worker_source_org: Any,
    ch_client: Any,
    tmp_path: Path,
) -> None:
    """Fails when the table reader does not import each of a container's 30 rows as a
    searchable copy with its title, link and tags, imports a row of another container
    or a row marked private, sends a tag the put sets itself, reads an unchanged row
    again on the next turn, does not upload the one row that was edited, or keeps the
    copy of the one row that was marked deleted."""
    base = control_plane_url
    org = worker_source_org(unique_org("table-turn"))
    records = _Records(ch_client, tmp_path)
    try:
        for number, word in enumerate(_WORDS, start=1):
            records.write(number, f"The {word} pump is primed before each shift.", minute=number)
        records.write(31, "The embergate pump is private.", minute=31, private=1)
        records.write(1, "The otherhull pump is elsewhere.", minute=32, repository="acme/gadgets")
        profile = parse_profile(json.dumps(records.profile()).encode())
        backend = ServiceBackend([profile])
        administrator = mint_test_token(org=org, namespaces=[DOCS], roles=["admin"], subject=HOST)
        made = _post(
            base,
            administrator,
            "knowledge.source.worker_assign",
            {
                "org": org,
                "namespace": DOCS,
                "name": NAME,
                "worker_subject": SERVICE,
                "reader": "table",
                "ref": "records",
                "generation": 1,
                "profile_digest": profile.digest,
                "selection": "listed",
                "changed_since": True,
                "items": [{"id": REPOSITORY}],
            },
        )
        assert made.status_code == 200 and made.json()["created"], made.text[:300]
        token = tmp_path / "loom-token"
        token.write_text(
            mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject=SERVICE)
        )
        token.chmod(0o400)
        loom = HttpLoom(origin=base, org=org, token=partial(read_token, token))
        reader = mint_test_token(org=org, namespaces=[DOCS], roles=["viewer"], subject="vera")

        def shown() -> dict[str, Any]:
            listed = _post(base, reader, "knowledge.source.list", {"org": org, "namespace": DOCS})
            assert listed.status_code == 200, listed.text[:300]
            (source,) = listed.json()["sources"]
            return dict(source["sync"])

        def hits(query: str, *tags: str) -> dict[str, dict[str, Any]]:
            """What a reader of the namespace finds for `query`, by the row's id: among
            the documents that carry every one of `tags`, when any is given."""
            search = {"org": org, "namespace": DOCS, "query": query, "top_k": 5}
            if tags:
                search.update(tags=list(tags), tags_every=True)
            found = _post(base, reader, "knowledge.search", search)
            assert found.status_code == 200, found.text[:300]
            return {
                hit["synced_from"]["document_id"]: hit
                for hit in found.json()["results"]
                if hit.get("synced_from")
            }

        try:
            await _until_idle(loom, backend)
            sync = shown()
            assert (sync["status"], sync["documents_seen"], sync["changed"]) == ("ok", 30, 30)
            first, last = f"{REPOSITORY}#1", f"{REPOSITORY}#30"
            found = hits("quillfen pump")
            hit = found[first]
            assert hit["source_class"] == "imported"
            assert (hit["title"], hit["source_link"]) == (
                "Record 1",
                f"https://tracker.example.test/{REPOSITORY}/records/1",
            )
            assert hit["synced_from"] == {
                "name": NAME,
                "kind": "table",
                "document_id": first,
                "synced_at": sync["verified_at"],
                "uploaded_by": SERVICE,
            }
            # Neither the private row nor the other container's row has a copy.
            every = {**found, **hits("embergate pump private"), **hits("otherhull pump elsewhere")}
            assert f"{REPOSITORY}#31" not in every and "acme/gadgets#1" not in every
            assert last in hits("dapplemere pump")
            # The copy carries the row's tags, without the one the put sets itself.
            assert first in hits("quillfen pump", "bug", "state:open")
            assert not hits("quillfen pump", "source:spoofed")

            # One row is edited and another is marked deleted; the next turn lists what
            # changed since the last one, uploads the one and retires the other's copy.
            records.write(1, "The quillfen pump is primed after the thornwick alarm.", minute=60)
            records.write(30, "The dapplemere pump is primed.", minute=61, deleted=1)
            writer = mint_test_token(org=org, namespaces=[DOCS], roles=["writer"], subject="wes")
            asked = _post(
                base,
                writer,
                "knowledge.source.sync_now",
                {"org": org, "namespace": DOCS, "name": NAME},
            )
            assert asked.status_code == 200, asked.text[:300]
            await _until_idle(loom, backend)
            sync = shown()
            assert (sync["status"], sync["documents_seen"]) == ("ok", 1)
            assert (sync["changed"], sync["removed"]) == (1, 1)
            assert first in hits("thornwick alarm")
            assert last not in hits("dapplemere pump")
        finally:
            await loom.aclose()
            await backend.aclose()
    finally:
        records.drop()
