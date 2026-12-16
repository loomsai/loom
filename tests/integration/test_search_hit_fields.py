"""A search hit's document fields, against a running server and its ClickHouse: a
`knowledge.search` hit and the knowledge section of `search.query` carry the title, the
source link and the source date of the hit's own document, read in the caller's org,
and a search that runs beside rewrites of two documents never serves one's title or
link on the other's hit."""

from __future__ import annotations

import asyncio
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "docs"
LINK = "https://pages.example.com/rota?tab=2"
SENT = "2024-05-01T12:00:00+02:00"
STORED = "2024-05-01T10:00:00+00:00"
ROTA = "The quillfeather lamp is trimmed at dusk by the keeper on watch."
TIDES = "The marrowgate sluice opens two hours before the spring tide."


async def _op(c: httpx.AsyncClient, op: str, org: str, **body: Any) -> dict[str, Any]:
    r = await c.post(f"/v1/{op}", json={"org": org, "namespace": NS, **body})
    assert r.status_code == 200, r.text
    return dict(r.json())


async def _hits(c: httpx.AsyncClient, org: str, query: str) -> dict[str, dict[str, Any]]:
    """`knowledge.search` hits by address (each document here is one chunk)."""
    found = await _op(c, "knowledge.search", org, query=query, top_k=10)
    return {hit["source_uri"]: hit for hit in found["results"]}


def _fields(hit: dict[str, Any]) -> tuple[Any, Any, Any]:
    return hit["title"], hit["source_link"], hit["source_modified_at"]


@pytest.mark.asyncio
async def test_a_hit_carries_its_documents_title_link_and_date(control_plane_url: str) -> None:
    """Fails when a hit of a caller-written document lacks its title, link or date, when
    the date is served as sent and not in UTC, when a document with none serves anything
    but an empty title and nulls, when `search.query` drops the fields, when an upsert
    that omits them leaves the old ones on the hit, or when another org's document at
    the same namespace and address lends its title."""
    org, other = unique_org("hit-fields"), unique_org("hit-fields-other")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await _op(
            c,
            "knowledge.upsert",
            org,
            source_uri="docs/rota.md",
            title="Lighthouse rota",
            content=ROTA,
            source_link=LINK,
            source_modified_at=SENT,
        )
        await _op(c, "knowledge.upsert", org, source_uri="docs/tides.md", content=TIDES)
        await _op(
            c,
            "knowledge.upsert",
            other,
            source_uri="docs/rota.md",
            title="Another org's rota",
            content=ROTA,
            source_link="https://elsewhere.example.com/rota",
        )

        hits = await _hits(c, org, ROTA)
        assert _fields(hits["docs/rota.md"]) == ("Lighthouse rota", LINK, STORED)
        assert hits["docs/rota.md"]["synced_from"] is None
        hits = await _hits(c, org, TIDES)
        assert _fields(hits["docs/tides.md"]) == ("", None, None)

        combined = await _op(c, "search.query", org, query=ROTA, top_k=5)
        by_uri = {hit["source_uri"]: hit for hit in combined["knowledge"]["results"]}
        assert _fields(by_uri["docs/rota.md"]) == ("Lighthouse rota", LINK, STORED)

        # An upsert replaces the title and the metadata whole: the hit follows.
        await _op(c, "knowledge.upsert", org, source_uri="docs/rota.md", title="Rota", content=ROTA)
        hits = await _hits(c, org, ROTA)
        assert _fields(hits["docs/rota.md"]) == ("Rota", None, None)


@pytest.mark.asyncio
async def test_a_search_during_a_rewrite_serves_only_its_own_documents_title(
    control_plane_url: str,
) -> None:
    """Eight searches beside upserts that swap each of two documents between its own two
    titles and links: fails when a hit shows a title or a link its address never had
    (the page's rows joined to hits by anything but the hit's own address), and when the
    settled search does not show each document's last title."""
    org = unique_org("hit-fields-race")
    documents = {"docs/rota.md": ROTA, "docs/tides.md": TIDES}

    def version(uri: str, n: int) -> dict[str, str]:
        name = uri.removeprefix("docs/").removesuffix(".md")
        return {
            "title": f"{name} v{n % 2}",
            "source_link": f"https://pages.example.com/{name}/{n % 2}",
        }

    had = {
        uri: {(v["title"], v["source_link"]) for v in (version(uri, 0), version(uri, 1))}
        for uri in documents
    }
    rounds = 4

    async def rewrite(c: httpx.AsyncClient, uri: str) -> None:
        for n in range(1, rounds + 1):
            await _op(
                c,
                "knowledge.upsert",
                org,
                source_uri=uri,
                content=documents[uri],
                **version(uri, n),
            )

    async def search(c: httpx.AsyncClient, query: str) -> list[dict[str, Any]]:
        found = await _op(c, "knowledge.search", org, query=query, top_k=10)
        return list(found["results"])

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=120) as c:
        for uri, content in documents.items():
            await _op(
                c, "knowledge.upsert", org, source_uri=uri, content=content, **version(uri, 0)
            )
        answers = await asyncio.gather(
            *(rewrite(c, uri) for uri in documents),
            *(search(c, query) for query in list(documents.values()) * 4),
        )
        served = [hit for hits in answers[len(documents) :] for hit in hits]
        assert {hit["source_uri"] for hit in served} == set(documents), "both documents were hit"
        for hit in served:
            assert (hit["title"], hit["source_link"]) in had[hit["source_uri"]], hit["source_uri"]

        for uri, content in documents.items():
            last = version(uri, rounds)
            hit = (await _hits(c, org, content))[uri]
            assert (hit["title"], hit["source_link"]) == (last["title"], last["source_link"])
