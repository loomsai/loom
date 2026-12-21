"""`contains_whole` on knowledge.search against a running server and its ClickHouse: in
every mode and ordered by date, a literal matched as a whole identifier keeps the
documents where it does not continue into an identifier character, the same literal
without the flag keeps every document that holds it, another organization's documents
are never returned, and a cursor of a whole-identifier page does not page a substring
search.

Each test writes its documents fresh, so they sit in a part that still has its text
index, and the index prunes that part by what the statement asks of it."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from tests.fixtures.read_surface import WHOLE_ID_DECOY, WHOLE_ID_MATCH, WHOLE_ID_NEEDLE
from tests.integration._resources import past_rate_limit, unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "docs"
MODES = ("hybrid", "semantic", "lexical")
# A word of every fixture text, so the lexical leg has a candidate in each.
QUERY = "ref here see now ends"
MATCH = {f"match-{n}" for n in range(len(WHOLE_ID_MATCH))}
DECOY = {f"decoy-{n}" for n in range(len(WHOLE_ID_DECOY))}
DATED = {"search_mode": "lexical", "order": "recent"}


async def _post(c: httpx.AsyncClient, op: str, org: str, **body: Any) -> httpx.Response:
    return await c.post(f"/v1/{op}", json={"org": org, "namespace": NS, **body})


async def _write(c: httpx.AsyncClient, org: str, docs: dict[str, str]) -> None:
    """Add one document per entry of `docs`, sent again after a rate limit: these tests
    are about what a search reads, not the pace of the writes."""
    entries = [{"source_uri": uri, "title": uri, "content": text} for uri, text in docs.items()]
    r = await past_rate_limit(
        lambda: _post(c, "knowledge.bulk_add", org, entries=entries, replace=True)
    )
    assert r.status_code == 200, r.text


async def _answer(c: httpx.AsyncClient, org: str, **body: Any) -> dict[str, Any]:
    """The answer of one search of the test's own namespace, sent again after a rate
    limit. The build under test serves every field sent."""
    request = {"query": QUERY, "namespace_scope": "this", "top_k": 20, **body}
    r = await past_rate_limit(lambda: _post(c, "knowledge.search", org, **request))
    assert r.status_code == 200, r.text
    answer = r.json()
    assert "ignored_args" not in answer, answer["ignored_args"]
    return dict(answer)


async def _uris(c: httpx.AsyncClient, org: str, **body: Any) -> set[str]:
    return {hit["source_uri"] for hit in (await _answer(c, org, **body))["results"]}


async def _corpus(c: httpx.AsyncClient, org: str) -> None:
    await _write(
        c,
        org,
        {
            **{f"match-{n}": text for n, text in enumerate(WHOLE_ID_MATCH)},
            **{f"decoy-{n}": text for n, text in enumerate(WHOLE_ID_DECOY)},
        },
    )


@pytest.mark.asyncio
async def test_a_whole_literal_keeps_only_whole_identifiers(control_plane_url: str) -> None:
    """Fails when a mode or the order by date returns a document where the literal
    continues into an identifier character, leaves out one in another case, between
    parentheses, before a closing full stop or before a ':' and a space, or when the
    literal without the flag stops matching inside longer identifiers. Also fails when
    the text index prunes `ref x-ab-12é here`: its text has the token `12é` and not
    `12`, so an index that took the literal's edge tokens from the match would drop it."""
    org = unique_org("whole-identifier")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await _corpus(c, org)
        literal = {"contains": WHOLE_ID_NEEDLE}
        for mode in MODES:
            assert await _uris(c, org, **literal, contains_whole=True, search_mode=mode) == MATCH
            assert await _uris(c, org, **literal, search_mode=mode) == MATCH | DECOY, mode
        assert await _uris(c, org, query="", **literal, contains_whole=True, **DATED) == MATCH
        assert await _uris(c, org, query="", **literal, **DATED) == MATCH | DECOY
        # The flag alone filters nothing.
        assert await _uris(c, org, contains_whole=True, search_mode="lexical") == MATCH | DECOY


@pytest.mark.asyncio
async def test_a_whole_literal_in_another_organization_is_not_returned(
    control_plane_url: str,
) -> None:
    """The whole match only narrows the scope the request reads: fails when it finds or
    names a document outside the caller's organization."""
    mine, theirs = unique_org("whole-identifier-mine"), unique_org("whole-identifier-theirs")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await _corpus(c, theirs)
        await _write(c, mine, {"mine": "ref no identifier here"})
        whole = {"contains": WHOLE_ID_NEEDLE, "contains_whole": True}
        for mode in MODES:
            answer = await _answer(c, mine, **whole, search_mode=mode)
            assert answer["results"] == [], mode
            assert not any(uri in str(answer) for uri in MATCH | DECOY), answer
        assert await _uris(c, theirs, **whole, search_mode="lexical") == MATCH


@pytest.mark.asyncio
async def test_a_whole_literal_cursor_pages_only_its_own_search(control_plane_url: str) -> None:
    """Fails when the cursor of a whole-identifier page reads a page of the same search
    without the flag, or when its pages together are not the documents it keeps."""
    org = unique_org("whole-identifier-cursor")
    whole = {"query": "", "contains": WHOLE_ID_NEEDLE, "contains_whole": True, **DATED}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await _corpus(c, org)
        first = await _answer(c, org, **whole, top_k=2)
        cursor = first["next_cursor"]
        assert cursor and len(first["results"]) == 2
        substring = {name: value for name, value in whole.items() if name != "contains_whole"}
        r = await _post(
            c, "knowledge.search", org, namespace_scope="this", top_k=2, cursor=cursor, **substring
        )
        assert r.status_code == 422, r.text
        assert r.json()["detail"]["code"] == "CURSOR_FILTERS_CHANGED", r.text
        seen = [hit["source_uri"] for hit in first["results"]]
        while cursor:
            page = await _answer(c, org, **whole, top_k=2, cursor=cursor)
            seen += [hit["source_uri"] for hit in page["results"]]
            cursor = page["next_cursor"]
        assert sorted(seen) == sorted(MATCH)
