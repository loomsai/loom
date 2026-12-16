"""memory.search through the server: a key ten sessions wrote is served as three rows,
its newest among them, and the other seven on later pages; an `as_of` read keeps the
row valid then.

The values are built for the checkout's fake embedder, which scores shared character
trigrams: each later day's value carries more words the query lacks, so days 1, 2 and 3
rank first and day 10 last, and rank alone never reaches the newest. The key shares no
word with the query, so no row ranks by its key. A server on another embedder ranks the
values its own way, so the test skips there.
"""

from __future__ import annotations

import sys
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "sdk" / "python"))
sys.path.insert(0, str(ROOT))

KEY = "site_alpha"
QUERY = "which city is the team office in"
CITIES = ["Lisbon", "Oslo", "Turin", "Ghent", "Malmo", "Split", "Tartu", "Porto", "Basel", "Cork"]
FILLER = (
    "ledger harbor violet quartz meadow copper lantern thistle marble saffron "
    "walnut ribbon glacier pepper anchor bramble cobalt dune ember fjord"
).split()


def _value(day: int) -> str:
    """Day 1 is the sentence alone; each later day adds two words the query lacks."""
    tail = " ".join(FILLER[: 2 * (day - 1)])
    return f"The team office is in the city of {CITIES[day - 1]}. {tail}".strip()


def _sessions(hits: list[dict[str, Any]]) -> list[str]:
    return [h["session_id"] for h in hits if h["memory_key"] == KEY]


@pytest.mark.asyncio
async def test_ten_sessions_of_one_key_serve_the_newest_row(
    control_plane_url: str, mint_test_token: Any
) -> None:
    from loom import Agent

    from tests.integration._eventually import eventually
    from tests.integration._resources import unique_org

    async with httpx.AsyncClient(base_url=control_plane_url, timeout=10) as c:
        health = (await c.get("/v1/health")).json()
    if not health["fake_embedding"]:
        pytest.skip("the asserted order is the fake n-gram embedder's")
    org, ns = unique_org("per-key-newest"), f"newest-{uuid.uuid4().hex[:8]}"
    tok = mint_test_token(org=org, namespaces=["*"])
    async with Agent(
        org=org, namespace=ns, agent="bot", base_url=control_plane_url, api_key=tok
    ) as a:
        for day in range(1, 11):
            await a.call(
                "memory.set",
                {
                    "memory_key": KEY,
                    "value": _value(day),
                    "session_id": f"s{day:02d}",
                    "valid_at": f"2025-03-{day:02d}T09:00:00Z",
                },
            )
        await a.call(
            "memory.set", {"memory_key": "standup_time", "value": "The team standup is at ten."}
        )

        first = await a.call(
            "memory.search", {"query": QUERY, "top_k": 5, "paging": True, "explain": True}
        )
        block = [h for h in first["results"] if h["memory_key"] == KEY]
        # The cap's two best-ranked rows, then the newest in the third's seat, ahead of
        # the other key.
        assert _sessions(first["results"]) == ["s01", "s02", "s10"], first["results"]
        newest = block[2]
        assert newest["valid_at"].startswith("2025-03-10"), newest
        assert first["results"][-1]["memory_key"] == "standup_time"
        assert first["candidates_total"] == 11 and first["next_page"], first
        # The list is in score order: the newest row holds its seat's score, and its
        # components name the seat and how far that score is above its own.
        scores = [h["rank_score"] for h in first["results"]]
        assert scores == sorted(scores, reverse=True), first["results"]
        assert newest["score_components"]["newest_of_key"] == 1.0, newest
        assert newest["score_components"]["rank_score"] == newest["rank_score"], newest
        own_score = newest["rank_score"] - newest["score_components"]["newest_of_key_lift"]
        assert all("newest_of_key" not in h["score_components"] for h in block[:2]), block

        async def read_page(handle: str) -> dict[str, Any] | None:
            # The page is parked by an unwaited insert: a read ahead of its flush finds none.
            served = await a.call("memory.search", {"query": QUERY, "top_k": 5, "page": handle})
            return served if served["results"] else None

        later: list[dict[str, Any]] = []
        page = first["next_page"]
        while page:
            served = await eventually(lambda h=page: read_page(h), description=f"page {page}")
            later.extend(served["results"])
            page = served.get("next_page")
        # The displaced third-ranked row and the six below it.
        assert sorted(_sessions(later)) == [f"s{day:02d}" for day in range(3, 10)], later
        # Rank alone would not have served the newest row: every row on a later page
        # outscores its own match, and the row whose seat it holds scores as it does.
        assert all(h["rank_score"] > own_score for h in later), (newest, later)
        displaced = next(h for h in later if h["session_id"] == "s03")
        assert displaced["rank_score"] == newest["rank_score"], (displaced, newest)

        # A valid-time `as_of` read ranks only the rows valid at its instant: on day 5
        # the newest of them holds the third seat, and the later days are not in the pool.
        then = await a.call(
            "memory.search",
            {"query": QUERY, "top_k": 5, "as_of": "2025-03-05T12:00:00Z", "explain": True},
        )
        assert _sessions(then["results"]) == ["s01", "s02", "s05"], then["results"]
        assert then["results"][2]["score_components"]["newest_of_key"] == 1.0, then["results"]
        assert then["candidates_total"] == 5, then
