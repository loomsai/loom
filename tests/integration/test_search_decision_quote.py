"""A decision mined from a meeting transcript, found by `search.query`: its memory hit
says where its outcome quote was said (the meeting's title, the speaker, the said time,
the offset and the recording link) without the quoted words, and its `next` reads the
transcript.

A defect these fail on: a memory hit served without `quote`, or with the quoted words, a
`quote.next` that reads anything but the quoted document, a title read from another
document.

Documents and mining run in-process; the reads a client makes go to the server. Skips
without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from tests.integration import _lineage as lineage
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected and the fake model chosen on
    purpose (the extractor refuses one it fell back to)."""
    from server.core.ch import get_client
    from server.settings import Settings, settings

    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    return unique_org("search-quote")


def _utc(text: str) -> datetime:
    """A served time as UTC: a time with no zone is UTC on the wire."""
    at = datetime.fromisoformat(text)
    return at.replace(tzinfo=UTC) if at.tzinfo is None else at


async def test_a_meeting_decision_hit_says_where_it_was_said_and_reads_the_transcript(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when `search.query`'s memory hit of a decision mined from a meeting lacks the
    meeting's title, Ben's turn, its offset or the recording link, carries the quoted
    words, or when replaying its `quote.next` does not return the whole transcript, its
    text and every turn to the last page of turns."""
    ns = "meetings"
    uri = await lineage.add_meeting(org, ns)
    (key,) = await lineage.mine(org, ns, uri)
    token = mint_test_token(org=org, namespaces=[ns], roles=["viewer"])
    async with httpx.AsyncClient(
        base_url=control_plane_url, headers={"Authorization": f"Bearer {token}"}, timeout=120
    ) as client:

        async def call(op: str, body: dict[str, Any]) -> dict[str, Any]:
            r = await client.post(f"/v1/{op}", json={"org": org, **body})
            assert r.status_code == 200, (op, r.status_code, r.text[:500])
            out: dict[str, Any] = r.json()
            return out

        async def quoted() -> dict[str, Any] | None:
            found = await call(
                "search.query",
                {
                    "namespace": ns,
                    "query": "ship the export on Friday",
                    "namespace_scope": "this",
                    "sections": ["memory"],
                },
            )
            hits = found["memory"]["results"]
            return next((h for h in hits if h["memory_key"] == key and h.get("quote")), None)

        hit = await eventually(quoted, max_wait=60, description="the decision hit's quote")
        assert hit is not None
        quote = hit["quote"]
        assert hit["origin"] == "meeting", hit
        assert {k: quote[k] for k in ("source_title", "speaker", "offset_start_ms")} == {
            "source_title": lineage.MEETING_TITLE,
            "speaker": "Ben",
            "offset_start_ms": 754000,
        }, quote
        assert _utc(quote["said_at"]) == lineage.MEETING_SAID_AT, quote
        assert (quote["offset_text"], quote["recording_file"]) == ("12:34 into the recording", 1)
        assert (quote["link"], quote["link_kind"]) == (lineage.RECORDING_LINK, "recording")
        assert quote["next"] == {
            "op": "knowledge.get",
            "arguments": {"source_uri": uri, "namespace": ns},
        }, quote
        assert "text" not in quote and "We ship the export" not in str(quote), quote

        read = quote["next"]
        doc = await call(read["op"], read["arguments"])
        # The transcript's turns, paged until the last page names no cursor.
        turns: list[dict[str, Any]] = []
        page: dict[str, Any] = {"include_turns": True}
        while True:
            paged = (await call(read["op"], {**read["arguments"], **page}))["discussion"]
            turns += paged["turns"]
            if not (cursor := paged.get("next_turns_cursor")):
                break
            page["turns_cursor"] = cursor
    assert doc["found"] is True and doc["source_uri"] == uri, doc
    assert doc["title"] == lineage.MEETING_TITLE, doc["title"]
    assert "We ship the export on Friday." in doc["content"], doc["content"][:300]
    assert "The customer demo is on Monday." in doc["content"], doc["content"][:300]
    assert [t["speaker"] for t in turns] == ["Ben", "Ana Ruiz"], turns
