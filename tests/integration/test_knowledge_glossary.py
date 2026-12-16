"""`glossary` on knowledge.search against a running server: a query that names a governed
definition by its alias also gets the passages that spell the term out, after the ordinary
hits and within a quarter of `top_k`; a query that names no definition answers the list it
answers without the option; the two refusals carry their codes."""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Any

import httpx
import pytest

from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

ARR = {
    "term": "annual recurring revenue",
    "aliases": ["ARR"],
    "body": "The yearly value of the active subscriptions.",
}
SPELLED = {"finance/spelled-1", "finance/spelled-2", "finance/spelled-3"}
DOCS = [
    # The term spelled out, with no word of the query `what is our ARR`.
    ("finance/spelled-1", "Annual recurring revenue is the yearly value of subscriptions."),
    ("finance/spelled-2", "The board reviews annual recurring revenue every quarter."),
    ("finance/spelled-3", "Sales forecasts annual recurring revenue by region."),
    # The alias too: an ordinary hit, never an added one.
    ("finance/both", "ARR, annual recurring revenue, is what our plan tracks."),
    # One word of the term only: no whole name.
    ("finance/partial", "Revenue grew in the third quarter of the year."),
    ("team/weekly", "What our team ships each week goes in the changelog."),
]


def _agent(control_plane_url: str, mint_test_token: Any, label: str) -> Any:
    from loom import Agent

    org, ns = unique_org(label), f"glossary-{uuid.uuid4().hex[:8]}"
    tok = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"], subject="lead")
    return Agent(org=org, namespace=ns, agent="bot", base_url=control_plane_url, api_key=tok)


async def _define(a: Any) -> None:
    """Write the documents and promote ARR's definition, so it is governed."""
    entries = [{"source_uri": uri, "title": uri, "content": text} for uri, text in DOCS]
    await a.call("knowledge.bulk_add", {"entries": entries, "replace": True})
    await a.memory.set("definition/arr", ARR, "definition", agent_id="-")
    got = await a.memory.get("definition/arr", agent_id="-")
    await a.memory.promote("definition/arr", agent_id="-", approved_sha256=got["content_sha256"])


async def _search(a: Any, query: str, **body: Any) -> dict[str, Any]:
    answer: dict[str, Any] = await a.call(
        "knowledge.search", {"query": query, "namespace_scope": "this", **body}
    )
    assert "ignored_args" not in answer, answer["ignored_args"]
    return answer


async def _expanded(a: Any, query: str, **body: Any) -> dict[str, Any]:
    """The answer with the glossary on, once the promoted definition is read."""

    async def answer() -> dict[str, Any] | None:
        got = await _search(a, query, glossary=True, **body)
        return got if got["glossary"]["status"] == "expanded" else None

    found: dict[str, Any] = await eventually(answer, description="the definition matched")
    return found


def _keys(hits: Iterable[dict[str, Any]]) -> list[tuple[str, int]]:
    return [(h["source_uri"], h["chunk_idx"]) for h in hits]


def _uris(hits: Iterable[dict[str, Any]]) -> list[str]:
    return [h["source_uri"] for h in hits]


@pytest.mark.asyncio
async def test_an_alias_brings_in_the_passages_that_spell_the_term_out(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when a spelled-out passage is missed with the option on or found with it off,
    when an added passage precedes an ordinary hit or displaces one the lexical or
    exact-key leg matched, when the answer holds more than `top_k` hits, when a passage
    the ordinary hits hold or one with part of a name is added, when more than a quarter
    of `top_k` is added, or when the receipt does not name the definition."""
    async with _agent(control_plane_url, mint_test_token, "glossary-alias") as a:
        await _define(a)
        query, mode = "what is our ARR", {"search_mode": "lexical", "top_k": 8}
        off = await _search(a, query, **mode)
        assert "glossary" not in off
        assert "finance/both" in _uris(off["results"])
        assert not SPELLED & set(_uris(off["results"]))

        on = await _expanded(a, query, **mode)
        ordinary = off["results"]
        place = [(h["source_uri"], h["chunk_idx"]) for h in on["results"][: len(ordinary)]]
        assert place == [(h["source_uri"], h["chunk_idx"]) for h in ordinary]
        added = on["results"][len(ordinary) :]
        assert len(added) == 2  # max(1, floor(0.25 * 8))
        assert set(_uris(added)) <= SPELLED
        assert all(h.get("glossary_name", "") == "annual recurring revenue" for h in added)

        receipt = on["glossary"]["definitions"]
        assert [(d["namespace"], d["memory_key"]) for d in receipt] == [
            (a.namespace, "definition/arr")
        ]
        assert receipt[0]["version"] > 0 and receipt[0]["promotion_event"]
        assert len(receipt[0]["content_sha256"]) == 64

        # A full page of hits that match the query's words gets nothing added.
        one = await _expanded(a, query, search_mode="lexical", top_k=1)
        assert _keys(one["results"]) == _keys(
            (await _search(a, query, search_mode="lexical", top_k=1))["results"]
        )
        assert not any(h.get("glossary_name") for h in one["results"])

        # A full hybrid page: an added passage takes the place of the lowest hit only the
        # vector leg found, and every hit the lexical or exact-key leg matched stays.
        hybrid = {"search_mode": "hybrid", "top_k": 4}
        full = (await _search(a, query, **hybrid))["results"]
        assert len(full) == 4
        mixed = await _expanded(a, query, **hybrid)
        served = mixed["results"]
        assert len(served) == 4
        ordinary_kept = _keys(h for h in served if not h.get("glossary_name"))
        assert ordinary_kept == [k for k in _keys(full) if k in ordinary_kept]
        direct = _keys(h for h in full if h["lexical_score"] > 0 or h["keys_matched"])
        assert set(direct) <= set(ordinary_kept)
        vector_only = [h for h in full if h["lexical_score"] <= 0 and not h["keys_matched"]]
        if vector_only and SPELLED - set(_uris(full)):
            assert [bool(h.get("glossary_name")) for h in served][-1]
            assert _keys([vector_only[-1]])[0] not in ordinary_kept

        # Room for four, and three passages hold a whole name: the one that holds a word
        # of the term only stays out.
        wide = await _expanded(a, query, search_mode="lexical", top_k=16)
        assert set(_uris(h for h in wide["results"] if h.get("glossary_name", ""))) == SPELLED


@pytest.mark.asyncio
async def test_a_query_that_names_no_definition_answers_the_baseline(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when the option changes the hits of a query that names no definition."""
    async with _agent(control_plane_url, mint_test_token, "glossary-baseline") as a:
        await _define(a)
        await _expanded(a, "what is our ARR")  # the definition is readable
        query = "how did revenue grow this quarter"
        off = await _search(a, query, top_k=5)
        on = await _search(a, query, top_k=5, glossary=True)
        assert on["glossary"] == {"status": "no_match", "definitions": []}
        key = [(h["source_uri"], h["chunk_idx"], h["score"]) for h in off["results"]]
        assert [(h["source_uri"], h["chunk_idx"], h["score"]) for h in on["results"]] == key
        assert not any(h.get("glossary_name", "") for h in on["results"])


@pytest.mark.asyncio
async def test_glossary_refusals_carry_their_codes_and_name_the_fix_first(
    control_plane_url: str,
) -> None:
    """Fails when a refusal answers 200 without the glossary or carries another code."""
    org = unique_org("glossary-refused")
    refused = {
        "GLOSSARY_NEEDS_LEXICAL": ({"search_mode": "semantic"}, "Set search_mode"),
        "GLOSSARY_ORDER_RECENT": ({"search_mode": "lexical", "order": "recent"}, "Set order"),
    }
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        for code, (body, fix) in refused.items():
            r = await c.post(
                "/v1/knowledge.search",
                json={"org": org, "namespace": "docs", "query": "ARR", "glossary": True, **body},
            )
            assert r.status_code == 422, r.text
            detail = r.json()["detail"]
            assert detail["code"] == code and detail["message"].startswith(fix), detail


@pytest.mark.asyncio
async def test_a_re_promotion_is_read_at_the_next_search_and_a_demotion_marks_nothing(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when a search that reads a re-promotion with a changed alias list still
    matches a dropped alias, misses the new one or names the old revision, or when a
    demoted definition still marks a passage."""
    async with _agent(control_plane_url, mint_test_token, "glossary-revised") as a:
        await _define(a)
        mode = {"search_mode": "lexical", "top_k": 8}
        first = (await _expanded(a, "what is our ARR", **mode))["glossary"]["definitions"][0]

        await a.memory.set(
            "definition/arr", {**ARR, "aliases": ["RRA"]}, "definition", agent_id="-"
        )
        got = await a.memory.get("definition/arr", agent_id="-")
        await a.memory.promote(
            "definition/arr", agent_id="-", approved_sha256=got["content_sha256"]
        )

        async def revised() -> dict[str, Any] | None:
            on = await _search(a, "what is our RRA", glossary=True, **mode)
            listed = on["glossary"]["definitions"]
            return (
                on if listed and listed[0]["promotion_event"] != first["promotion_event"] else None
            )

        on = await eventually(revised, description="the re-promotion read")
        [receipt] = on["glossary"]["definitions"]
        assert on["glossary"]["status"] == "expanded"
        assert receipt["content_sha256"] == got["content_sha256"] != first["content_sha256"]
        assert receipt["version"] > first["version"]
        assert {h["source_uri"] for h in on["results"] if h.get("glossary_name", "")} <= SPELLED
        dropped = await _search(a, "what is our ARR", glossary=True, **mode)
        assert dropped["glossary"] == {"status": "no_match", "definitions": []}

        await a.call("memory.demote", {"memory_key": "definition/arr", "agent": "-"})

        async def withdrawn() -> dict[str, Any] | None:
            on = await _search(a, "what is our RRA", glossary=True, **mode)
            return on if on["glossary"]["status"] == "no_match" else None

        demoted = await eventually(withdrawn, description="the demotion read")
        assert demoted["glossary"]["definitions"] == []
        assert not any(h.get("glossary_name", "") for h in demoted["results"])


async def _promote(control_plane_url: str, token: str, org: str, ns: str, value: Any) -> None:
    """Share `value` as `definition/arr` of `ns`, governed."""
    from loom import Agent

    async with Agent(
        org=org, namespace=ns, agent="bot", base_url=control_plane_url, api_key=token
    ) as a:
        await a.memory.set("definition/arr", value, "definition", agent_id="-")
        got = await a.memory.get("definition/arr", agent_id="-")
        await a.memory.promote(
            "definition/arr", agent_id="-", approved_sha256=got["content_sha256"]
        )


@pytest.mark.asyncio
async def test_an_alias_two_namespaces_define_differently_adds_nothing(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when an alias whose meaning differs between the compared namespaces adds a
    passage or hides an alternative, or when the same definition shared in two
    namespaces is reported as ambiguous."""
    from loom import Agent

    org = unique_org("glossary-ambiguous")
    home, sales, copy = (f"{n}-{uuid.uuid4().hex[:6]}" for n in ("home", "sales", "copy"))
    tok = mint_test_token(org=org, namespaces=["*"], roles=["admin", "writer"], subject="lead")
    other = {"term": "average revenue rate", "aliases": ["ARR"], "body": "Per-seat revenue."}
    for ns, value in ((home, ARR), (sales, other), (copy, ARR)):
        await _promote(control_plane_url, tok, org, ns, value)
    async with Agent(
        org=org, namespace=home, agent="bot", base_url=control_plane_url, api_key=tok
    ) as a:
        entries = [{"source_uri": uri, "title": uri, "content": text} for uri, text in DOCS]
        await a.call("knowledge.bulk_add", {"entries": entries, "replace": True})
        query, mode = "what is our ARR", {"search_mode": "lexical", "top_k": 8}
        off = await _search(a, query, **mode)

        async def compared(*namespaces: str) -> dict[str, Any] | None:
            got = await _search(
                a, query, glossary=True, glossary_namespaces=list(namespaces), **mode
            )
            listed = {d["namespace"] for d in got["glossary"]["definitions"]}
            return got if listed == set(namespaces) else None

        ambiguous = await eventually(lambda: compared(home, sales), description="both read")
        assert ambiguous["glossary"]["status"] == "ambiguous"
        assert _uris(ambiguous["results"]) == _uris(off["results"])
        assert not any(h.get("glossary_name", "") for h in ambiguous["results"])
        hashes = {d["content_sha256"] for d in ambiguous["glossary"]["definitions"]}
        assert len(hashes) == 2

        same = await eventually(lambda: compared(home, copy), description="both read")
        assert same["glossary"]["status"] == "expanded"
        assert len({d["content_sha256"] for d in same["glossary"]["definitions"]}) == 1
        assert set(_uris(same["results"][len(off["results"]) :])) <= SPELLED


@pytest.mark.asyncio
async def test_glossary_namespaces_are_capped_and_each_checked_as_a_read(
    control_plane_url: str, mint_test_token: Any
) -> None:
    """Fails when a ninth namespace is accepted, or when a namespace the caller holds no
    role on is skipped instead of refused. Neither named namespace exists here; one that
    exists under another principal is `test_cross_principal_leakage.py`'s case."""
    org = unique_org("glossary-authz")
    mine, theirs = f"mine-{uuid.uuid4().hex[:6]}", f"theirs-{uuid.uuid4().hex[:6]}"
    tok = mint_test_token(org=org, namespaces=[mine], roles=["writer"], subject="reader")
    body = {"org": org, "namespace": mine, "query": "what is our ARR", "glossary": True}
    headers = {"Authorization": f"Bearer {tok}"}
    async with httpx.AsyncClient(base_url=control_plane_url, timeout=60) as c:
        nine = [f"ns-{i}" for i in range(9)]
        r = await c.post(
            "/v1/knowledge.search", json={**body, "glossary_namespaces": nine}, headers=headers
        )
        assert r.status_code == 422, r.text
        alone = await c.post(
            "/v1/knowledge.search", json={**body, "glossary_namespaces": [mine]}, headers=headers
        )
        assert alone.status_code == 200, alone.text
        refused = await c.post(
            "/v1/knowledge.search",
            json={**body, "glossary_namespaces": [mine, theirs]},
            headers=headers,
        )
        absent = await c.post(
            "/v1/knowledge.search",
            json={**body, "glossary_namespaces": [mine, f"{theirs}-none"]},
            headers=headers,
        )
        assert refused.status_code == absent.status_code == 403, refused.text
        assert refused.json()["detail"]["code"] == absent.json()["detail"]["code"]
