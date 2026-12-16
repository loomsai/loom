"""A Zoom source's recording links, topic title and participants against a running server
and a real ClickHouse: sync passes run in-process (`source_sync.run_sync`) over a Zoom
fake. With links off a hit carries no link; turning them on needs the source's name, and
the next pass adds the passcode-free share link the reads then serve; turning them off
stops serving it at once and the next pass blanks it; no row of any table holds the
passcode. A new instance is titled by its topic, its sections stay content, and its
passage is in `context.pack` with its turn labels.

A defect these fail on: a link served while the switch is off, a passcode stored, a link
the off pass leaves stored, a topic title that makes a transcript's sections noise, and a
participant's email served to a viewer.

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

from tests.integration._resources import unique_org

NAME = "weekly-planning"
MEETING = "84512345678"
INSTANCE = "aB3dE5fG7hJ9kL1mN3pQ5r=="
PASSCODE = "Zq81SECRETpass"
SHARE = "https://acme.zoom.us/rec/share/Wk1y2z3"
LINES = (
    ("Ana Ruiz", "Welcome, today we settle the zeppelin cache question."),
    ("Ben", "We should drop the zeppelin session cache before the launch."),
    ("Ana Ruiz", "Agreed, the zeppelin cache costs more than it saves."),
)


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=120
    )


def _ok(r: httpx.Response) -> dict[str, Any]:
    assert r.status_code == 200, f"{r.status_code} {r.text[:300]}"
    return r.json()


def _seed(ch_client: Any, org: str, ns: str) -> None:
    """A recording source, as an add stores it (an add needs a reachable store)."""
    config = {"provider": "zoom", "ids": [MEETING]}
    row = [org, ns, NAME, str(uuid.uuid4()), "recording", json.dumps(config), "not-sealed"]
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


def _vtt(started: datetime) -> str:
    cues = ["WEBVTT", ""]
    for n, (speaker, text) in enumerate(LINES):
        cues += [str(n + 1), f"00:00:{12 * n:02d}.000 --> 00:00:{12 * n + 10:02d}.000"]
        cues += [f"{speaker}: {text}", ""]
    return "\n".join(cues)


@pytest.fixture
def zoom(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """The store one instance answers from: its topic, share link (with a passcode),
    participants and one transcript file; every recording read counted."""
    from server.clients import recording
    from server.knowledge.app import sources as source_ops

    started = (datetime.now(UTC) - timedelta(days=2)).replace(microsecond=0)
    at = started.strftime("%Y-%m-%dT%H:%M:%SZ")
    state: dict[str, Any] = {"started": started, "recording_reads": 0}

    async def token(credential: str) -> Any:
        scopes = {"meeting:read:list_past_participants:admin", "cloud_recording:read:admin"}
        return recording.ZoomToken("zoom-token", frozenset(scopes))

    async def instances(token: str, meeting_id: str) -> list[dict[str, Any]]:
        return [{"uuid": INSTANCE, "start_time": at}]

    async def found(token: str, instance: str) -> dict[str, Any]:
        state["recording_reads"] += 1
        transcript = {
            "file_type": "TRANSCRIPT",
            "status": "completed",
            "download_url": "https://acme.zoom.us/rec/download/t.vtt",
            "recording_start": at,
        }
        share = f"{SHARE}?pwd={PASSCODE}"
        return {"topic": "Weekly  sync", "share_url": share, "recording_files": [transcript]}

    async def participants(token: str, instance: str) -> list[dict[str, Any]]:
        return [
            {"name": "Ana Ruiz", "user_email": "Ana@Acme.com", "id": "u1"},
            {"name": "Ben", "user_email": "", "id": "u2"},
        ]

    async def download(token: str, url: str, *, max_bytes: int) -> str:
        return _vtt(started)

    monkeypatch.setattr(source_ops, "credential_of", lambda src: '{"account_id": "a"}')
    monkeypatch.setattr(recording, "zoom_token", token)
    monkeypatch.setattr(recording, "zoom_instances", instances)
    monkeypatch.setattr(recording, "zoom_recording", found)
    monkeypatch.setattr(recording, "zoom_participants", participants)
    monkeypatch.setattr(recording, "zoom_download", download)
    return state


async def _pass(org: str, ns: str) -> None:
    from server.knowledge.app.source_sync import run_sync

    done = await run_sync(org=org, namespace=ns, only=NAME)
    assert done.failed == 0, done.errors


def _hit(url: str, token: str, at: dict[str, Any]) -> dict[str, Any]:
    body = {**at, "query": "drop the zeppelin session cache", "top_k": 5}
    results = _ok(_post(url, token, "knowledge.search", body))["results"]
    [hit] = [h for h in results if h.get("discussion")]
    return hit


def _stored_links(ch_client: Any, org: str, ns: str) -> list[str]:
    return [
        str(r[0])
        for r in ch_client.query(
            "SELECT recording_link FROM loom.discussion_turns FINAL "
            "WHERE org = {org:String} AND namespace = {ns:String}",
            parameters={"org": org, "ns": ns},
        ).result_rows
    ]


def _passcode_rows(ch_client: Any, org: str) -> list[str]:
    """Every table that holds a source's documents, maps or controls, any version, read
    whole: the ones whose text holds the passcode."""
    held = []
    for table in (
        "loom.discussion_turns",
        "loom.documents",
        "loom.chunks",
        "loom.knowledge_source_controls",
        "loom.code_index_state",
    ):
        rows = ch_client.query(
            f"SELECT * FROM {table} WHERE org = {{org:String}}", parameters={"org": org}
        ).result_rows
        held += [table for row in rows if PASSCODE in repr(row) or "pwd=" in repr(row)]
    return held


@pytest.mark.asyncio
async def test_links_follow_the_switch_and_no_passcode_is_stored(
    control_plane_url: str, ch_client: Any, mint_test_token: Any, zoom: dict[str, Any]
) -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client

    org, ns = unique_org("rec-links"), f"rl-{uuid.uuid4().hex[:8]}"
    url = control_plane_url
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ana@acme.com")
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="vic@acme.com")
    at = {"org": org, "namespace": ns}
    source = {**at, "name": NAME}
    _seed(ch_client, org, ns)
    await get_client().connect()

    # Off (no controls row): the instance is written, titled by its topic, with no link.
    await _pass(org, ns)
    hit = _hit(url, viewer, at)
    said = hit["discussion"]
    assert said["recording_link"] is None and hit.get("source_link") in (None, "")
    assert said["offset_text"].endswith("into the recording")
    assert hit["noise"] is False
    got = _ok(_post(url, viewer, "knowledge.get", {**at, "source_uri": hit["source_uri"]}))
    assert got["title"].startswith("Weekly sync · ")
    assert got["discussion"]["participants"] == [
        {"name": "Ana Ruiz", "email": None},
        {"name": "Ben", "email": None},
    ]
    shown = _ok(_post(url, admin, "knowledge.get", {**at, "source_uri": hit["source_uri"]}))
    assert shown["discussion"]["participants"][0]["email"] == "ana@acme.com"
    listed = _ok(_post(url, viewer, "knowledge.list", {**at, "fields": ["title"]}))["rows"]
    assert [d.get("topic") for d in listed] == ["Weekly sync"]

    # The pack prints the passage with its turn labels.
    query = {"agent": "a", "query": "drop the zeppelin session cache", "include_knowledge": True}
    pack = _ok(_post(url, viewer, "context.pack", {**at, **query}))
    assert any(hit["source_uri"] in d["citation"] for d in pack["discussion"])
    assert " speaker=" in pack["rendered"] and " offset=" in pack["rendered"]

    # On needs the source's name, then the next pass adds the link.
    refused = _post(url, admin, "knowledge.source.update", {**source, "recording_links": True})
    assert refused.status_code == 422, refused.text[:300]
    detail = refused.json()["detail"]
    assert detail["code"] == "CONFIRM_REQUIRED" and detail["transcripts"] == 1
    on = {**source, "recording_links": True, "confirm": NAME.upper()}
    assert _ok(_post(url, admin, "knowledge.source.update", on))["recording_links"] is True
    await _pass(org, ns)
    assert _stored_links(ch_client, org, ns) == [SHARE]
    linked = _hit(url, viewer, at)
    assert linked["discussion"]["recording_link"] == SHARE
    inspected = _ok(_post(url, admin, "knowledge.source.inspect", source))
    assert inspected["recording_links"] is True and inspected["participants"] == "available"

    # Off: the next read serves no link, and the next pass blanks the stored one.
    off = {**source, "recording_links": False}
    assert _ok(_post(url, admin, "knowledge.source.update", off))["recording_links"] is False
    assert _hit(url, viewer, at)["discussion"]["recording_link"] is None
    await _pass(org, ns)
    assert _stored_links(ch_client, org, ns) == [""]
    assert _passcode_rows(ch_client, org) == []
