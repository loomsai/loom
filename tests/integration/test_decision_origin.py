"""Where a decision came from, on the real schema: a decision mined from a meeting
transcript reads `origin` `meeting`, is written with `valid_at` = when its outcome quote
was said, and serves that quote with its turn (speaker, turn id, offset text, the
recording link) on `memory.get`, `memory.get_by_id` and `decision.precedents`; a decision
recorded through `decision.record` reads `recorded` with no quote; a pinned decision
whose document was deleted reads `source_gone: true` on both gets once the lineage
worker's backfill keeps its edge, and one whose document is live reads `false`.

A defect these fail on: a quote stored without its turn (a quote located against another
text than the map's, a turn taken from the model), a `valid_at` left unset or set to the
item time, a read path that serves no `origin`, a `source_gone` computed from anything
but the row's own kept edge.

Documents, mining and the backfill run in-process; the reads a client makes go to the
server. Runs under both authorities (the `integration-postgres` job names the file).
Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.memory.domain.lineage import EXTRACTOR_AGENT
from tests.integration import _lineage as lineage
from tests.integration._eventually import eventually
from tests.integration._resources import unique_org

pytestmark = pytest.mark.asyncio

RECORDING = lineage.RECORDING_LINK
OUTCOME = lineage.MEETING_OUTCOME
SAID_AT = lineage.MEETING_SAID_AT


@pytest.fixture
async def org(ch_client: Any, monkeypatch: pytest.MonkeyPatch) -> str:
    """A fresh org, with this process's client connected and the fake model chosen on
    purpose (the extractor refuses one it fell back to)."""
    from server.core.ch import get_client
    from server.settings import Settings, settings

    await get_client().connect()
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)
    return unique_org("decision-origin")


def _utc(text: str) -> datetime:
    """A served time as UTC: a time with no zone is UTC on the wire."""
    at = datetime.fromisoformat(text)
    return at.replace(tzinfo=UTC) if at.tzinfo is None else at


Call = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]


@asynccontextmanager
async def _caller(base: str, token: str, org: str) -> AsyncIterator[Call]:
    """A call of an op over HTTP as `token`, inside the org; it asserts a 200."""
    async with httpx.AsyncClient(
        base_url=base, headers={"Authorization": f"Bearer {token}"}, timeout=120
    ) as client:

        async def call(op: str, body: dict[str, Any]) -> dict[str, Any]:
            r = await client.post(f"/v1/{op}", json={"org": org, **body})
            assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:500]}"
            out: dict[str, Any] = r.json()
            return out

        yield call


async def test_a_meeting_decision_cites_the_turn_of_its_quote_on_every_read(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a decision mined from a meeting transcript is not `meeting`, has no
    `valid_at` at its outcome's turn, or when `memory.get`, `memory.get_by_id` or
    `decision.precedents` serve its quote without Ben's turn, its offset text or the
    recording link."""
    ns = "meetings"
    uri = await lineage.add_meeting(org, ns)
    (key,) = await lineage.mine(org, ns, uri)
    row = (await lineage.rows(org, ns))[key]
    (edge,) = await lineage.edges(org, namespace=ns, memory_key=key)
    assert edge["origin"] == "meeting"

    token = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    async with _caller(control_plane_url, token, org) as call:
        by_id = await call("memory.get_by_id", {"memory_id": row["memory_id"]})
        got = await call(
            "memory.get",
            {"namespace": ns, "agent": EXTRACTOR_AGENT, "user_id": "-", "memory_key": key},
        )
        body = {"namespace": ns, "query": "ship the export on Friday", "top_k": 5}

        async def precedent() -> dict[str, Any] | None:
            found = (await call("decision.precedents", body))["precedents"]
            return next((p for p in found if p["memory_key"] == key), None)

        served = await eventually(
            precedent, max_wait=60, description="the decision to be a precedent"
        )
    assert by_id["origin"] == "meeting" and by_id["source_gone"] is False, by_id
    assert _utc(by_id["valid_at"]) == SAID_AT, by_id["valid_at"]
    quote = by_id["quote"]
    assert {k: quote[k] for k in ("text", "speaker", "offset_start_ms", "recording_file")} == {
        "text": OUTCOME,
        "speaker": "Ben",
        "offset_start_ms": 754000,
        "recording_file": 1,
    }, quote
    assert quote["turn_id"] is not None and _utc(quote["said_at"]) == SAID_AT
    assert (quote["offset_text"], quote["time_precision"]) == ("12:34 into the recording", "turn")
    assert (quote["link"], quote["link_kind"], quote["recording_files"]) == (
        RECORDING,
        "recording",
        1,
    ), quote
    assert (got["origin"], got["quote"], got["source_gone"]) == ("meeting", quote, False), got
    assert served is not None
    assert (served["origin"], served["memory_id"]) == ("meeting", row["memory_id"]), served
    assert (served["quote"]["speaker"], served["quote"]["turn_id"]) == ("Ben", quote["turn_id"])


async def test_a_recorded_decision_reads_recorded_with_no_quote(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a decision an agent records reads as mined, or serves a quote."""
    ns = "recorded"
    token = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    async with _caller(control_plane_url, token, org) as call:
        rec = await call(
            "decision.record",
            {
                "namespace": ns,
                "agent": "claude-code",
                "category": "deploy",
                "scenario": "runner image for the export jobs",
                "reasoning": "The runner image drifted twice this month.",
                "outcome": "pin the runner image by digest",
            },
        )
        got = await call(
            "memory.get",
            {"namespace": ns, "agent": "claude-code", "memory_key": rec["memory_key"]},
        )
        by_id = await call("memory.get_by_id", {"memory_id": got["memory_id"]})
    assert (got["origin"], got["check_flags"], got["quote"], got["source_gone"]) == (
        "recorded",
        [],
        None,
        False,
    ), got
    assert (by_id["origin"], by_id["quote"]) == ("recorded", None), by_id


async def test_a_kept_decision_whose_document_is_gone_reads_source_gone(
    org: str, control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when a pinned decision whose document was deleted, once the backfill keeps
    its edge, does not read `source_gone: true` on both gets, or when a decision whose
    document is live reads it."""
    ns = "decisions"
    await lineage.add(org, ns, "design/storage.md")
    await lineage.add(org, ns, "design/retries.md")
    gone = await lineage.record_as_extractor(
        org,
        ns,
        f"knowledge:{ns}/design/storage.md#Page reads",
        "Page reads",
        "Readers fetch one page of rows at a time.",
    )
    live = await lineage.record_as_extractor(
        org,
        ns,
        f"knowledge:{ns}/design/retries.md#Retries",
        "Retries",
        "Writes retry three times with backoff.",
    )
    await lineage.pin(org, ns, gone)
    await lineage.delete(org, ns, "design/storage.md")
    assert await lineage.backfill(org, ns) == 2
    kept = await lineage.edges(org, namespace=ns, memory_key=gone)
    assert [(e["state"], e["kept_by"]) for e in kept] == [("kept", "pinned")], kept

    rows = await lineage.rows(org, ns)
    token = mint_test_token(org=org, namespaces=[ns], roles=["writer"])
    async with _caller(control_plane_url, token, org) as call:
        for key, want in ((gone, True), (live, False)):
            got = await call(
                "memory.get",
                {"namespace": ns, "agent": EXTRACTOR_AGENT, "user_id": "-", "memory_key": key},
            )
            by_id = await call("memory.get_by_id", {"memory_id": rows[key]["memory_id"]})
            for out in (got, by_id):
                assert (out["origin"], out["source_gone"]) == ("document", want), (key, out)
