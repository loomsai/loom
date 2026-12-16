"""Transcript uploads on the real schema: a `.transcript.json` file uploaded over HTTP and
ingested (the job run in this process, as a worker pass runs it) keeps a turn map whose
low-confidence spans cover the words scored below the threshold and no others; a search
hit serves them at offsets in its own content, `context.pack` prints the passage as
stored with the words on a line of their own, and a quote copied from the passage is
found (AC-T6). A synced Zoom recording's hit says it has no confidence. A `.vtt` upload
stores the text and turns the same file gets synced from Zoom (AC-T7).

A defect these fail on: a span over a word scored above the threshold, a span counted in
the document's text but served on a hit's content, a pack that changes the passage or
prints the words inside it, a VTT read differently from Zoom's, and a column the table
refuses for an upload's map.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from server.knowledge.app import ingest_run
from server.knowledge.domain.transcripts import parse_vtt, recording_turn_map
from server.knowledge.store import discussion_turns, ingestions
from tests.integration._in_process import run
from tests.integration._resources import unique_org
from tests.integration.test_discussion_turns import _listed, _write_recording

pytestmark = pytest.mark.usefixtures("ch_target_required")

LOW = {"Friday", "eighteen"}
TRANSCRIPT = {
    "title": "Pricing review",
    "started_at": "2026-11-03T14:00:00Z",
    "recording_link": "https://meet.example.com/rec/abc?pwd=secret",
    "participants": [{"name": "Ana Ruiz", "email": "ana@example.com"}],
    "turns": [
        {
            "speaker": "Ana Ruiz",
            "speaker_email": "ana@example.com",
            "start": 754.0,
            "end": 760.0,
            "text": "The quarterly zeppelin pricing ships on Friday at eighteen percent.",
            "words": [
                {"text": w, "start": 754.0 + 0.4 * i, "confidence": 0.3 if w in LOW else 0.9}
                for i, w in enumerate(
                    "The quarterly zeppelin pricing ships on Friday at eighteen percent.".split()
                )
            ],
        },
        {"speaker": "Ben", "start": 760.0, "end": 765.0, "text": "Fine by me.", "confidence": 0.9},
    ],
}

VTT = """WEBVTT

1
00:00:01.000 --> 00:00:04.000
<v Ana Ruiz>We keep the zeppelin cache for one more quarter.</v>

2
00:00:04.000 --> 00:00:06.000
<v Ben>Agreed.</v>
"""


async def _work(org: str, ns: str, ingestion_id: str) -> str | None:
    """Run the job as a worker pass that took it does, in this process."""
    job = await ingestions.get_ingestion(org, ns, ingestion_id)
    assert job is not None, ingestion_id
    return await ingest_run.take_and_run(job)


def _post(c: httpx.Client, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = c.post(f"/v1/{op}", json=body)
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    return dict(r.json())


def _ingest(c: httpx.Client, org: str, ns: str, data: bytes, filename: str, uri: str) -> None:
    up = c.post(
        "/v1/knowledge.upload",
        params={
            "org": org,
            "namespace": ns,
            "filename": filename,
            "sha256": hashlib.sha256(data).hexdigest(),
        },
        content=data,
    )
    assert up.status_code == 201, up.text
    assert up.json()["format"] == "transcript"
    at = {"org": org, "namespace": ns}
    job = _post(
        c, "knowledge.ingest", {**at, "upload_id": up.json()["upload_id"], "source_uri": uri}
    )
    assert run(lambda: _work(org, ns, job["ingestion_id"])) == "ready"
    status = _post(c, "knowledge.ingest_status", {**at, "ingestion_id": job["ingestion_id"]})
    assert (status["state"], status["format"], status["retrieval"]) == (
        "ready",
        "transcript",
        "ready",
    )


def _client(url: str, token: str) -> httpx.Client:
    return httpx.Client(base_url=url, headers={"Authorization": f"Bearer {token}"}, timeout=120)


def test_an_uploaded_transcript_reports_its_low_confidence_words_beside_the_text(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    org, ns, uri = unique_org("transcript-up"), f"tu-{uuid.uuid4().hex[:8]}", "uploads/pricing"
    at = {"org": org, "namespace": ns}
    token = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="wes")
    with _client(control_plane_url, token) as c:
        _ingest(c, org, ns, json.dumps(TRANSCRIPT).encode(), "pricing.transcript.json", uri)
        doc = _post(c, "knowledge.get", {**at, "source_uri": uri})
        assert doc["title"] == "Pricing review"
        text = doc["content"]

        key = (ns, uri, doc["revision"])
        stored = run(lambda: discussion_turns.turn_maps_many(org, [key]))[key]
        assert sorted(text[a:b] for a, b, _, _ in stored.low_confidence) == ["Friday", "eighteen"]
        assert stored.confidence_available
        assert stored.recording_link == "https://meet.example.com/rec/abc"
        assert [s for _, _, s, _ in stored.low_confidence] == [0.3, 0.3]

        body = {**at, "query": "zeppelin pricing friday", "top_k": 5}
        [hit] = [h for h in _post(c, "knowledge.search", body)["results"] if h["source_uri"] == uri]
        spans = hit["discussion"]["low_confidence_spans"]
        assert sorted(hit["content"][s["char_start"] : s["char_end"]] for s in spans) == [
            "Friday",
            "eighteen",
        ]
        assert {s["offset_ms"] for s in spans} == {756_400, 757_200}
        assert hit["discussion"]["turns"][0]["asr_confidence"] == pytest.approx(
            (0.3 * 2 + 0.9 * 8) / 10, abs=1e-6
        )

        pack = _post(
            c,
            "context.pack",
            {**at, "agent": "a", "query": "zeppelin pricing friday", "include_knowledge": True},
        )
        rendered = pack["rendered"]
        passage = "Ana Ruiz: The quarterly zeppelin pricing ships on Friday at eighteen percent."
        assert passage in text and passage in rendered
        [unsure] = [line for line in rendered.splitlines() if "Low-confidence words" in line]
        assert unsure.strip() == (
            "Low-confidence words, check the recording: Friday at 12:36 into the recording,"
            " eighteen at 12:37 into the recording"
        )

        check = {"citations": [{"ref": {"key": uri, "version": doc["revision"]}, "quote": passage}]}
        [answer] = _post(c, "knowledge.citations.check", {**at, **check})["citations"]
        assert answer["verdict"] == "found"


def test_a_zoom_hit_says_it_has_no_confidence(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    org, ns = unique_org("transcript-zoom"), f"tz-{uuid.uuid4().hex[:8]}"
    f = _listed(uuid.uuid4().hex[:10])
    run(lambda: _write_recording(org, ns, f))
    token = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="wes")
    with _client(control_plane_url, token) as c:
        body = {"org": org, "namespace": ns, "query": "point of the review", "top_k": 3}
        hits = _post(c, "knowledge.search", body)["results"]
    assert hits
    for h in hits:
        assert h["discussion"]["confidence_available"] is False
        assert h["discussion"]["low_confidence_spans"] == []


def test_a_vtt_upload_reads_as_the_same_file_synced_from_zoom(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    org, ns, uri = unique_org("transcript-vtt"), f"tv-{uuid.uuid4().hex[:8]}", "uploads/cache.vtt"
    token = mint_test_token(org=org, namespaces=[ns], roles=["writer"], subject="wes")
    with _client(control_plane_url, token) as c:
        _ingest(c, org, ns, VTT.encode(), "cache.vtt", uri)
        doc = _post(c, "knowledge.get", {"org": org, "namespace": ns, "source_uri": uri})
    text, synced = recording_turn_map(parse_vtt(VTT), recording_start=None, item_time=None)
    assert doc["content"] == text
    key = (ns, uri, doc["revision"])
    stored = run(lambda: discussion_turns.turn_maps_many(org, [key]))[key]
    assert stored.turns == synced.turns
    assert (stored.time_precision, stored.confidence_available) == ("turn", False)
