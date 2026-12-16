"""Refuted and set-aside rows, end to end: every printed line that serves one carries its
label under one legend, its use guidance is inspect-only with its own reason, a search
serves it below a current row of equal relevance, and session start, with a query or
without, and `memory.stack` leave it out, as a reader that lists a file's rows itself
does before its limit.

The state tags are written through the store in the test process and copied onto the
row's vector rows, as the kind writers write them (`kinds_ops.add_tags`). Runs against a
real Control Plane + ClickHouse (LOOM_BASE_URL); the fake embedder and LLM do.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from server.memory.domain.served_label import REFUTED_PART, SET_ASIDE_PART
from tests.integration.kinds_ops import KindsNamespace, add_tags, kinds_namespace

pytestmark = pytest.mark.asyncio

PATH = "src/cache/warm.py"
CLAIM = "Warming the cache before a deploy halves the first-minute latency"
QUERY = "warming the cache before a deploy"
REFUTED_TAGS = ["kind-status:refuted", "kind-status-by:exp:cache-run", "kind-status-on:2026-12-14"]
REFUTED = "(refuted by exp:cache-run, 14 Dec)"
ASIDE_TAGS = ["set-aside:constraint", "set-aside-on:2026-12-15", "set-aside-note:infra budget cut"]
ASIDE = '(set aside: a constraint, "infra budget cut", 15 Dec)'


@pytest.fixture
async def ns(control_plane_url: str, mint_test_token: Any) -> AsyncIterator[KindsNamespace]:
    async with kinds_namespace(control_plane_url, mint_test_token, "kindlabels") as opened:
        yield opened


async def _write(
    ns: KindsNamespace, key: str, value: str, memory_type: str, tags: list[str], **kw: Any
) -> None:
    """Write the row, then its state tags as a kind writer does."""
    written = await ns.set(key, value, memory_type, **kw)
    await add_tags(ns, written["memory_id"], tags)


async def test_a_refuted_hypothesis_is_labelled_on_every_read(ns: KindsNamespace) -> None:
    await _write(ns, "hyp:warm-cache", CLAIM, "hypothesis", REFUTED_TAGS, files=[PATH])

    answer = await ns.searched({"hyp:warm-cache"}, QUERY, render="reader")
    (hit,) = [h for h in answer["results"] if h["memory_key"] == "hyp:warm-cache"]
    assert hit["kind_state"]["status"] == "refuted"
    assert hit["use_guidance"]["next_step"] == "inspect_only"
    assert hit["use_guidance"]["reasons"][0] == "evidence_refuted"
    assert REFUTED in answer["reader_block"] and REFUTED_PART in answer["reader_block"]

    pack = await ns.call("context.pack", mode="task", query=QUERY)
    assert REFUTED in pack["rendered"] and REFUTED_PART in pack["rendered"]
    reasons = ns.guidance(pack, "hyp:warm-cache")["use_guidance"]["reasons"]
    assert reasons[0] == "evidence_refuted"

    for_file = await ns.call("memory.for_file", path=PATH)
    assert [h["memory_key"] for h in for_file["hits"]] == ["hyp:warm-cache"]
    assert REFUTED in for_file["rendered"] and REFUTED_PART in for_file["rendered"]
    assert for_file["hits"][0]["use_guidance"]["reasons"][0] == "evidence_refuted"


async def test_a_set_aside_row_is_findable_and_ranked_below(ns: KindsNamespace) -> None:
    # The set-aside row is the closer match: only its state puts it below the current one.
    await _write(ns, "exp:warm-cache", f"{QUERY} halves the latency", "experiment", ASIDE_TAGS)
    await ns.set("warm_cache_note", CLAIM, "semantic")

    answer = await ns.searched({"exp:warm-cache", "warm_cache_note"}, QUERY, explain=True)
    keys = [h["memory_key"] for h in answer["results"]]
    assert keys.index("warm_cache_note") < keys.index("exp:warm-cache")
    (aside,) = [h for h in answer["results"] if h["memory_key"] == "exp:warm-cache"]
    assert aside["score_components"]["not_current_places"] < 0
    assert aside["kind_state"]["set_aside"]["reason"] == "constraint"
    assert (aside["use_guidance"]["next_step"], aside["use_guidance"]["reasons"][0]) == (
        "inspect_only",
        "not_pursued",
    )
    reader = await ns.search(QUERY, render="reader")
    assert ASIDE in reader["reader_block"] and SET_ASIDE_PART in reader["reader_block"]


async def test_neither_appears_in_the_primer(ns: KindsNamespace) -> None:
    # Pinned, so session start and the stack would list each first if they listed it; the
    # open hypothesis is pinned too, so each surface has a row it does serve.
    await _write(ns, "hyp:warm-cache", CLAIM, "hypothesis", REFUTED_TAGS, pinned=True)
    await _write(ns, "exp:warm-cache", f"Tried: {QUERY}", "experiment", ASIDE_TAGS, pinned=True)
    await ns.set("hyp:open", f"{CLAIM} on Fridays", "hypothesis", pinned=True)
    await ns.searched({"hyp:warm-cache", "exp:warm-cache", "hyp:open"}, QUERY)

    # Session start lists without a query, and searches with one (a resumed session).
    for asked in ({}, {"query": QUERY}):
        rendered = (await ns.call("context.pack", mode="startup", **asked))["rendered"]
        assert "hyp:open" in rendered, asked
        for key in ("hyp:warm-cache", "exp:warm-cache"):
            assert key not in rendered, (key, asked)
        assert REFUTED_PART not in rendered and SET_ASIDE_PART not in rendered, asked
    stacked = {e["memory_key"] for e in (await ns.call("memory.stack"))["entries"]}
    assert "hyp:open" in stacked
    assert not {"hyp:warm-cache", "exp:warm-cache"} & stacked


async def test_a_file_listing_keeps_its_places_for_standing_rows(ns: KindsNamespace) -> None:
    # Pinned, each would rank first and take one of the two places if the statement kept it.
    await _write(ns, "hyp:warm-cache", CLAIM, "hypothesis", REFUTED_TAGS, files=[PATH], pinned=True)
    await _write(
        ns, "exp:warm-cache", f"Tried: {QUERY}", "experiment", ASIDE_TAGS, files=[PATH], pinned=True
    )
    await ns.set("warm_cache_note", f"{CLAIM} on Fridays", "semantic", files=[PATH])
    await ns.set("warm_cache_rule", "Warm the cache from the replica", "semantic", files=[PATH])

    # A review brief or a lesson lists through `listing_rows`, which no op serves alone.
    from server.core.ch import get_client
    from server.memory.api.models_for_file import MemoryForFileInput
    from server.memory.app.for_file import listing_rows

    ch = get_client()
    await ch.connect()
    try:
        rows, _ = await listing_rows(
            MemoryForFileInput(org=ns.org, namespace=ns.namespace, path=PATH, top_k=2)
        )
    finally:
        await ch.disconnect()
    assert {r["memory_key"] for r in rows} == {"warm_cache_note", "warm_cache_rule"}
