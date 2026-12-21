"""`search.query`'s literal filters against a running server and its ClickHouse: its
knowledge section serves the hits `knowledge.search` serves under the same filters, in the
same order, the sections that cannot apply a filter are skipped and the answer stays
complete, a literal match is served under any similarity floor, `literal: "auto"` ranks
the document that holds the query's identifier first, its conversations under `contains`
are the turns `conversation.search` finds by the same phrase, `phrase` is named in
`ignored_args`, and another organization's documents are never returned or counted.

Each test writes its documents fresh, so they sit in a part that still has its text
index, and the index prunes that part by what the statement asks of it."""

from __future__ import annotations

import uuid
from typing import Any

import httpx
import pytest

from tests.fixtures.read_surface import WHOLE_ID_DECOY, WHOLE_ID_MATCH, WHOLE_ID_NEEDLE
from tests.integration._resources import past_rate_limit, unique_org

pytestmark = pytest.mark.usefixtures("ch_target_required")

NS = "docs"
# A word of every fixture text, so the lexical leg has a candidate in each.
QUERY = "ref here see now ends"
MATCH = {f"match-{n}" for n in range(len(WHOLE_ID_MATCH))}
DECOY = {f"decoy-{n}" for n in range(len(WHOLE_ID_DECOY))}
WHOLE = {"contains": WHOLE_ID_NEEDLE, "contains_whole": True}


async def _post(c: httpx.AsyncClient, op: str, org: str, **body: Any) -> dict[str, Any]:
    """The answer of `op` in the test's namespace, sent again after a rate limit."""
    request = {"org": org, "namespace": NS, **body}
    r = await past_rate_limit(lambda: c.post(f"/v1/{op}", json=request))
    assert r.status_code == 200, r.text
    return dict(r.json())


async def _write(c: httpx.AsyncClient, org: str, docs: dict[str, str]) -> None:
    entries = [{"source_uri": uri, "title": uri, "content": text} for uri, text in docs.items()]
    await _post(c, "knowledge.bulk_add", org, entries=entries, replace=True)


async def _corpus(c: httpx.AsyncClient, org: str) -> None:
    await _write(
        c,
        org,
        {
            **{f"match-{n}": text for n, text in enumerate(WHOLE_ID_MATCH)},
            **{f"decoy-{n}": text for n, text in enumerate(WHOLE_ID_DECOY)},
        },
    )


async def _search(c: httpx.AsyncClient, org: str, **body: Any) -> dict[str, Any]:
    """`search.query` of the test's namespace; the build under test serves every field."""
    request = {"query": QUERY, "top_k": 20, "namespace_scope": "this", **body}
    answer = await _post(c, "search.query", org, **request)
    assert "ignored_args" not in answer, answer["ignored_args"]
    return answer


def _uris(section: dict[str, Any]) -> list[str]:
    return [hit["source_uri"] for hit in section["results"]]


def _refs(section: dict[str, Any]) -> list[str]:
    return [hit["ref"] for hit in section["results"]]


def _legs(answer: dict[str, Any]) -> dict[str, tuple[str, str | None]]:
    return {leg["leg"]: (leg["state"], leg.get("reason")) for leg in answer["coverage"]["legs"]}


def _knowledge_leg(answer: dict[str, Any]) -> dict[str, Any]:
    (leg,) = [leg for leg in answer["coverage"]["legs"] if leg["leg"] == "knowledge"]
    return dict(leg)


@pytest.mark.asyncio
async def test_the_knowledge_section_serves_what_knowledge_search_serves(
    control_plane_url: str,
) -> None:
    """Fails when the knowledge section under a literal filter serves other hits than
    `knowledge.search` with the same fields or in another order, a document lacking the
    literal, or when a section that cannot apply the filter runs or leaves the answer
    incomplete."""
    org = unique_org("search-literal")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await _corpus(c, org)
        for fields, conversations in [
            ({"contains": WHOLE_ID_NEEDLE}, ("searched", None)),
            (WHOLE, ("skipped", "filtered_out")),
            ({"uri_prefix": ["match-"]}, ("skipped", "filtered_out")),
        ]:
            # No floor: the hits a filter without a literal keeps rank by meaning alone.
            answer = await _search(c, org, min_similarity=0, **fields)
            direct = await _post(
                c, "knowledge.search", org, query=QUERY, top_k=20, namespace_scope="this", **fields
            )
            assert _refs(answer["knowledge"]) == _refs(direct), fields
            expected = MATCH | DECOY if fields == {"contains": WHOLE_ID_NEEDLE} else MATCH
            assert set(_uris(answer["knowledge"])) == expected, fields
            legs = _legs(answer)
            assert legs["knowledge"][0] == "searched", fields
            assert legs["conversations"] == conversations, fields
            for name in ("memory", "profile", "tracker"):
                assert legs[name] == ("skipped", "filtered_out"), (fields, name)
            assert answer["coverage"]["complete"] is True, fields


@pytest.mark.asyncio
async def test_a_literal_match_is_served_under_any_floor(control_plane_url: str) -> None:
    """Fails when the similarity floor leaves out a document that holds the request's
    literal, when `min_similarity` is not the floor applied, or when the hits it leaves
    out are not counted."""
    org = unique_org("search-literal-floor")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await _corpus(c, org)
        strict = await _search(c, org, sections=["knowledge"], min_similarity=0.95)
        loose = await _search(c, org, sections=["knowledge"], min_similarity=0)
        assert set(_uris(loose["knowledge"])) == MATCH | DECOY
        assert strict["coverage"]["trimmed"].get("below_floor", 0) == len(
            loose["knowledge"]["results"]
        ) - len(strict["knowledge"]["results"])
        assert len(strict["knowledge"]["results"]) < len(loose["knowledge"]["results"])
        literal = await _search(c, org, sections=["knowledge"], min_similarity=0.95, **WHOLE)
        assert set(_uris(literal["knowledge"])) == MATCH
        assert all(hit["matched_by"][0] == "literal" for hit in literal["knowledge"]["results"])
        assert "below_floor" not in literal["coverage"]["trimmed"]


@pytest.mark.asyncio
async def test_auto_ranks_the_document_holding_the_identifier_first(
    control_plane_url: str,
) -> None:
    """Fails when `literal: "auto"` serves a document the query's meaning ranks higher
    ahead of the one holding the identifier it names, or when the coverage leg does not
    say a literal match leads."""
    org = unique_org("search-literal-auto")
    query = "why does the deploy pipeline fail on x-ab-12"
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await _write(
            c,
            org,
            {
                "near": "why does the deploy pipeline fail: the deploy pipeline fails often",
                "holder": "ticket x-ab-12 is closed",
                "decoy": "ticket x-ab-123 is closed",
            },
        )
        for op in ("search.query", "knowledge.search"):
            body = {"query": query, "top_k": 5, "literal": "auto", "namespace_scope": "this"}
            if op == "search.query":
                answer = await _search(c, org, sections=["knowledge"], min_similarity=0, **body)
                hits, legs = answer["knowledge"]["results"], answer["coverage"]["legs"]
            else:
                answer = await _post(c, op, org, **body)
                hits, legs = answer["results"], answer["coverage"]["legs"]
            assert hits[0]["source_uri"] == "holder", (op, [h["source_uri"] for h in hits])
            assert "literal" in hits[0]["matched_by"], op
            assert all("literal" not in h["matched_by"] for h in hits[1:]), op
            (knowledge,) = [leg for leg in legs if leg["leg"] == "knowledge"]
            assert knowledge["literal"] == "first", op
        plain = await _post(
            c, "knowledge.search", org, query=query, top_k=5, namespace_scope="this"
        )
        assert all("literal" not in h["matched_by"] for h in plain["results"])


@pytest.mark.asyncio
async def test_contains_finds_the_turns_conversation_search_finds_by_phrase(
    agent: Any, control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when the conversation section under `contains` serves other turns than
    `conversation.search` with the same text as its phrase."""
    token = mint_test_token(org=agent.org, roles=["admin"], subject="test-suite-admin")
    headers = {"Authorization": f"Bearer {token}"}
    identity = {"org": agent.org, "namespace": agent.namespace}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60, headers=headers) as c:
        r = await c.post("/v1/conversation.set_logging", json={**identity, "enabled": True})
        assert r.status_code == 200, r.text
        code = f"ECONNRESET{uuid.uuid4().hex[:6]}"
        tid = f"thr-{uuid.uuid4().hex[:6]}"
        await agent.conversations.append(tid, uuid.uuid4().hex, "user", "deploy the proxy")
        await agent.conversations.append(
            tid, uuid.uuid4().hex, "assistant", f"the deploy failed with {code} twice"
        )
        await agent.conversations.append(tid, uuid.uuid4().hex, "user", f"{code} again today")
        body = {**identity, "agent": "*", "namespace_scope": "this", "top_k": 5}
        r = await c.post(
            "/v1/conversation.search",
            json={**body, "query": "", "phrase": code, "search_mode": "lexical"},
        )
        assert r.status_code == 200, r.text
        direct = [hit["ref"] for hit in r.json()["hits"]]
        r = await c.post("/v1/search.query", json={**body, "query": "why", "contains": code})
        assert r.status_code == 200, r.text
        served = [hit["ref"] for hit in r.json()["conversations"]["results"]]
    assert len(direct) == 2 and served == direct


@pytest.mark.asyncio
async def test_phrase_is_named_in_ignored_args(control_plane_url: str) -> None:
    """Fails when a call that still sends `phrase` is refused, or served without being
    told the field was not read and which one replaced it."""
    org = unique_org("search-literal-phrase")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        answer = await _post(
            c, "search.query", org, query=QUERY, namespace_scope="this", phrase=WHOLE_ID_NEEDLE
        )
    assert "phrase" in answer["ignored_args"]
    assert answer["did_you_mean"] == {"phrase": "contains"}


@pytest.mark.asyncio
async def test_a_literal_in_another_organization_is_not_returned(control_plane_url: str) -> None:
    """The literal filters only narrow the scope the request reads: fails when they find,
    name or count a document outside the caller's organization."""
    mine, theirs = unique_org("search-literal-mine"), unique_org("search-literal-theirs")
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        await _corpus(c, theirs)
        await _write(c, mine, {"mine": "ref no identifier here"})
        named = {"query": f"where is {WHOLE_ID_NEEDLE}", "literal": "auto"}
        for fields, literal in (
            ({"contains": WHOLE_ID_NEEDLE}, "filter"),
            (WHOLE, "filter"),
            (named, "none"),
        ):
            # No floor: a hit the search read is served or counted, never dropped unsaid.
            answer = await _search(c, mine, min_similarity=0, **fields)
            served = answer["knowledge"]["results"]
            assert set(_uris(answer["knowledge"])) <= {"mine"}, fields
            assert not any(uri in str(answer) for uri in MATCH | DECOY), fields
            cov, leg = answer["coverage"], _knowledge_leg(answer)
            assert not any(cov.get("trimmed", {}).values()), (fields, cov)
            assert not any(cov.get("withheld", {}).values()), (fields, cov)
            assert (leg["hits"], leg.get("held_back")) == (len(served), None), (fields, leg)
            assert leg["literal"] == literal, (fields, leg)
        theirs_answer = await _search(c, theirs, **WHOLE)
        assert set(_uris(theirs_answer["knowledge"])) == MATCH
        assert _knowledge_leg(theirs_answer)["hits"] == len(MATCH)
