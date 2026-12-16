"""The turn backfill on the real schema: transcripts written as an older build's sync
wrote them, with no turn map, and a decision the extractor mined from one of them, gain
the map of their revision after one `turn_backfill.run_backfill`, run in-process over a
Zoom fake, and nothing else of them changes; `knowledge.source.inspect` counts them
before and after.

A defect these fail on: a backfill that writes a document, chunk or memory row (a new
revision, title or metadata key, a chunk hash, a decision mined again), restates a
decision's citation or lineage edge, writes a map at another revision than the row's,
gives a Meet export end times, leaves a transcript the store no longer has pending or
gives it turns, a pending statement the table refuses, and inspect counts that disagree
with the stored maps.

Skips without LOOM_BASE_URL and LOOM_CH_HOST.
"""

from __future__ import annotations

import json
import os
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration import _lineage as lineage
from tests.integration._resources import unique_org

ZOOM = "weekly-planning"
DRIVE = "meet-notes"
MEETING = "84512345678"
KEPT = "aB3dE5fG7hJ9kL1mN3pQ5r=="
GONE = "zY8xW6vU4tS2rQ0pO9nM7l=="
FOLDER = "1AbCdEfGhIjKlMnOp"
LINES = (
    ("Ana Ruiz", "Welcome, today we settle the zeppelin cache question."),
    ("Ben", "We should drop the zeppelin session cache before the launch."),
)
MEET_EXPORT = (
    "## **Planning sync**\n\n# **Attendees**\n\nAna Ruiz, Ben\n\n# **Transcript**\n\n"
    "### 00:00:05\n\nAna Ruiz: The zeppelin cache goes first.\n\n"
    "Ben: Then the session store.\n\n### 00:01:10\n\nBen: Agreed on both.\n\n"
    "### Meeting ended after 00:02:03 👋\n\n"
    "*This editable transcript was computer generated and might contain errors. "
    "People can also change the text after it was created.*\n"
)


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=120
    )
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    return r.json()


def _seed(ch_client: Any, org: str, ns: str, name: str, kind: str, config: dict[str, Any]) -> None:
    """A shared source, as an add stores it (an add needs a reachable store)."""
    row = [org, ns, name, str(uuid.uuid4()), kind, json.dumps(config), "not-sealed"]
    ch_client.insert(
        "loom.knowledge_sources",
        [[*row, "ana", True, "shared"]],
        column_names=[
            "org",
            "namespace",
            "name",
            "source_id",
            "kind",
            "config_json",
            "credential_enc",
            "created_by",
            "active",
            "credential_mode",
        ],
    )


def _vtt() -> str:
    cues = ["WEBVTT", ""]
    for n, (speaker, text) in enumerate(LINES):
        cues += [str(n + 1), f"00:00:{12 * n:02d}.000 --> 00:00:{12 * n + 10:02d}.000"]
        cues += [f"{speaker}: {text}", ""]
    return "\n".join(cues)


@pytest.fixture
def zoom(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The store: both instances while `gone` is empty, then without those it names."""
    from server.clients import recording
    from server.knowledge.app import sources as source_ops

    started = (datetime.now(UTC) - timedelta(days=40)).replace(microsecond=0)
    state: dict[str, Any] = {"at": started.strftime("%Y-%m-%dT%H:%M:%SZ"), "gone": set()}

    async def token(credential: str) -> Any:
        return recording.ZoomToken("zoom-token", frozenset({"cloud_recording:read:admin"}))

    async def found(token: str, instance: str) -> dict[str, Any] | None:
        if instance in state["gone"]:
            return None
        transcript = {
            "file_type": "TRANSCRIPT",
            "status": "completed",
            "download_url": "https://acme.zoom.us/rec/download/t.vtt",
            "recording_start": state["at"],
        }
        return {"topic": "Weekly sync", "share_url": "", "recording_files": [transcript]}

    async def download(token: str, url: str, *, max_bytes: int) -> str:
        return _vtt()

    monkeypatch.setattr(source_ops, "credential_of", lambda src, warn=True: '{"account_id": "a"}')
    monkeypatch.setattr(recording, "zoom_token", token)
    monkeypatch.setattr(recording, "zoom_recording", found)
    monkeypatch.setattr(recording, "zoom_download", download)
    return state


def _instance(uuid_: str, at: str) -> dict[str, Any]:
    from server.clients import recording

    return {
        "id": uuid_,
        "name": f"Meeting {MEETING} {at[:10]} {at[11:16]} UTC",
        "modifiedTime": at,
        "uri": f"https://api.zoom.us/v2/meetings/{recording.uuid_path(uuid_)}/recordings",
        "meeting_id": MEETING,
    }


async def _write_as_an_older_build(org: str, ns: str, zoom: dict[str, Any]) -> list[str]:
    """Each transcript written as an older build's sync wrote it: the document through the
    sync's write, with no map. Their addresses, the Zoom ones first."""
    from server.knowledge.app import source_sync, source_sync_recording
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.knowledge.store import sources as source_store
    from server.memory.domain.provenance import pipeline_actor

    zoom_src = await source_store.get_source(org, ns, ZOOM)
    drive_src = await source_store.get_source(org, ns, DRIVE)
    assert zoom_src is not None and drive_src is not None
    session = source_sync_recording.Session("zoom", "zoom-token")
    reader = source_sync_recording.ZoomDiscussionSource(zoom_src, session, recording_links=False)
    written = []
    with pipeline_actor(SYNC_WORKER_ACTOR):
        for uuid_ in (KEPT, GONE):
            f = _instance(uuid_, zoom["at"])
            item = await reader.fetch(source_sync_recording.listing_meta(f), new=False)
            assert await source_sync.write_document(
                zoom_src,
                f,
                f["uri"],
                item.text,
                ingested_format="transcript",
                source_date=f["modifiedTime"],
            )
            written.append(f["uri"])
        f = {
            "id": "file-1",
            "name": "Planning sync - Transcript",
            "modifiedTime": zoom["at"],
            "mimeType": "application/vnd.google-apps.document",
        }
        uri = "https://docs.google.com/document/d/file-1"
        assert await source_sync.write_document(
            drive_src, f, uri, MEET_EXPORT, ingested_format="transcript"
        )
        written.append(uri)
    return written


def _rows(ch_client: Any, org: str, ns: str) -> dict[str, Any]:
    """Every row a backfill must leave as it was: each document's versions, text hash,
    title, metadata and revision, each chunk's hash, and every version of the namespace's
    memory rows and lineage edges. Every version is read, with no FINAL, so a rewrite
    with the same values still shows."""
    params = {"org": org, "ns": ns}
    scope = "WHERE org = {org:String} AND namespace = {ns:String}"
    return {
        "documents": ch_client.query(
            "SELECT source_uri, version, revision, content_sha256, title, metadata "
            f"FROM loom.documents {scope} ORDER BY source_uri, version",
            parameters=params,
        ).result_rows,
        "chunks": ch_client.query(
            f"SELECT source_uri, content_sha256 FROM loom.chunks {scope} "
            "ORDER BY source_uri, content_sha256",
            parameters=params,
        ).result_rows,
        "memory": ch_client.query(
            "SELECT memory_key, version, content_sha256, source_resource_id "
            f"FROM loom.memory {scope} ORDER BY memory_key, version",
            parameters=params,
        ).result_rows,
        "edges": ch_client.query(
            "SELECT memory_key, source_uri, doc_revision, quotes, version "
            f"FROM loom.decision_sources {scope} ORDER BY memory_key, source_uri, version",
            parameters=params,
        ).result_rows,
    }


def _maps(ch_client: Any, org: str, ns: str) -> dict[str, tuple[str, int, list[Any]]]:
    return {
        str(uri): (str(precision), int(revision), list(ends))
        for uri, precision, revision, ends in ch_client.query(
            "SELECT source_uri, time_precision, revision, turn_end_ms "
            "FROM loom.discussion_turns FINAL WHERE org = {org:String} AND namespace = {ns:String}",
            parameters={"org": org, "ns": ns},
        ).result_rows
    }


@pytest.mark.asyncio
async def test_older_transcripts_gain_their_maps_and_nothing_else_changes(
    control_plane_url: str,
    ch_client: Any,
    mint_test_token: Any,
    zoom: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client
    from server.knowledge.app import turn_backfill
    from server.knowledge.store import sources as source_store
    from server.settings import Settings, settings

    # The fake model, chosen on purpose: the extractor refuses one it fell back to.
    monkeypatch.setattr(settings, "llm_provider", "fake")
    monkeypatch.setattr(Settings, "llm_provider_inferred", lambda self: False)

    org, ns = unique_org("turn-backfill"), f"tb-{uuid.uuid4().hex[:8]}"
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ana@acme.com")
    _seed(ch_client, org, ns, ZOOM, "recording", {"provider": "zoom", "ids": [MEETING]})
    _seed(ch_client, org, ns, DRIVE, "gdrive", {"folder_ids": [FOLDER]})
    await get_client().connect()
    kept, gone, export = await _write_as_an_older_build(org, ns, zoom)
    assert _maps(ch_client, org, ns) == {}
    # The decision the extractor mined from the kept transcript, as an older build's sync
    # mined it: its row cites the transcript and its edge names the transcript's revision.
    (key,) = await lineage.mine(org, ns, kept)
    decisions = await lineage.rows(org, ns)
    edges = await lineage.edges(org, namespace=ns)
    assert [(e["memory_key"], e["source_uri"]) for e in edges] == [(key, kept)]
    at = {"org": org, "namespace": ns}
    pending = _post(control_plane_url, admin, "knowledge.source.inspect", {**at, "name": ZOOM})
    assert pending["time_precision_counts"] == {"turn": 0, "marker": 0, "section": 0, "pending": 2}
    before = _rows(ch_client, org, ns)
    assert before["memory"]

    # The store has since lost one of the two instances. Only this test's sources run.
    zoom["gone"].add(GONE)
    every = source_store.all_active_sources

    async def ours() -> list[Any]:
        return [s for s in await every() if s.org == org]

    monkeypatch.setattr(source_store, "all_active_sources", ours)
    result = await turn_backfill.run_backfill(deadline_s=600.0)
    assert (result.failed, result.errors) == (0, [])

    maps = _maps(ch_client, org, ns)
    assert {uri: m[0] for uri, m in maps.items()} == {
        kept: "turn",
        gone: "section",
        export: "marker",
    }
    revisions = {str(r[0]): int(r[2]) for r in before["documents"]}
    assert {uri: m[1] for uri, m in maps.items()} == {uri: revisions[uri] for uri in maps}
    # A Meet export's turns have a start and no end.
    assert maps[export][2] and all(end < 0 for end in maps[export][2])
    # Nothing else changed. The mining leg mines a document again only when the
    # `source_revision` or `text_sha256` in its metadata differs from what it mined, and the
    # metadata is as it was; the decision keeps its row, citation and edge.
    assert _rows(ch_client, org, ns) == before
    assert await lineage.rows(org, ns) == decisions
    assert await lineage.edges(org, namespace=ns) == edges
    assert edges[0]["doc_revision"] == maps[kept][1]

    zoom_after = _post(control_plane_url, admin, "knowledge.source.inspect", {**at, "name": ZOOM})
    assert zoom_after["time_precision_counts"] == {
        "turn": 1,
        "marker": 0,
        "section": 1,
        "pending": 0,
    }
    shown = {d["source_uri"]: d["time_precision"] for d in zoom_after["documents"]}
    assert shown == {kept: "turn", gone: "section"}
    drive_after = _post(control_plane_url, admin, "knowledge.source.inspect", {**at, "name": DRIVE})
    assert drive_after["time_precision_counts"] == {
        "turn": 0,
        "marker": 1,
        "section": 0,
        "pending": 0,
    }
    [doc] = drive_after["documents"]
    assert doc["time_precision"] == "marker" and doc["item_time"].startswith(zoom["at"][:10])

    # A second pass finds nothing pending and writes nothing.
    again = await turn_backfill.run_backfill(deadline_s=600.0)
    assert not again.counted.any() and _maps(ch_client, org, ns) == maps
