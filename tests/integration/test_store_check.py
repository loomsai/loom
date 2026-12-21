"""Follow-the-store against a running server and a real ClickHouse, under either memory
authority: a recording source's store check is started, run by the
`knowledge_store_check` worker until done, previewed and confirmed as a pending change,
and once its hour has passed the governance pass removes the transcript Zoom answered it
no longer has, and the decision cascade the decision mined from it alone; nothing Zoom
refused to answer about goes, nor its decision. The transcripts and decisions are written
in-process as the sync worker and the extractor write them; the check's start, both
workers and the cascade run in-process, with Zoom's answers (`recording.zoom_token`,
`zoom_instances`, `recording_state`) patched there."""

from __future__ import annotations

import json
import os
import time
import uuid
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration import _lineage as lineage
from tests.integration._resources import unique_org
from tests.integration._sources import put_source

ORG = unique_org("store-check")
NAME = "board-calls"
OP = "knowledge.source.set_retention"
MEETING = "84512345678"


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=60
    )


def _live(url: str, token: str, ns: str, uri: str) -> bool:
    got = _post(url, token, "knowledge.get", {"org": ORG, "namespace": ns, "source_uri": uri})
    assert got.status_code == 200, got.text[:300]
    body = got.json()
    return bool(body.get("found")) and not body.get("superseded")


def _seed(ch_client: Any, ns: str, source_id: str) -> None:
    """A shared recording source, as an add stores it (an add needs a reachable store)."""
    config = {"provider": "zoom", "ids": [MEETING]}
    put_source(
        ch_client,
        {
            "org": ORG,
            "namespace": ns,
            "name": NAME,
            "source_id": source_id,
            "kind": "recording",
            "config_json": json.dumps(config),
            "credential_enc": "not-sealed",
            "created_by": "ana",
            "active": True,
            "credential_mode": "shared",
        },
    )


def _due_now(ch_client: Any, ns: str, change_id: str) -> None:
    """The change's hour has passed: a newer version of its row, due a minute ago."""
    rows = ch_client.query(
        "SELECT * FROM loom.knowledge_source_changes FINAL WHERE org = {org:String} "
        "AND namespace = {ns:String} AND source_name = {name:String} "
        "AND change_id = {id:String}",
        parameters={"org": ORG, "ns": ns, "name": NAME, "id": change_id},
    )
    row = dict(zip(rows.column_names, rows.result_rows[0], strict=True))
    row["deletes_at"] = datetime.now(UTC).replace(tzinfo=None) - timedelta(minutes=1)
    row["version"] = int(row["version"]) + 1
    ch_client.insert("loom.knowledge_source_changes", [list(row.values())], column_names=list(row))


async def _write(ns: str, uuid_: str, at: datetime) -> str:
    """One transcript as a recording turn writes it: its instance uuid in
    `metadata.ingested_from`, its meeting's start as its item time."""
    from server.knowledge.app import source_sync
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.knowledge.store import sources as store
    from server.memory.domain.provenance import pipeline_actor

    src = await store.get_source(ORG, ns, NAME)
    assert src is not None
    uri = f"https://api.zoom.us/v2/meetings/{uuid_}/recordings"
    item = {"id": uuid_, "name": uri, "modifiedTime": at.isoformat()}
    with pipeline_actor(SYNC_WORKER_ACTOR):
        written = await source_sync.write_document(
            src,
            item,
            uri,
            f"Speaker 1: the board reviewed item {uuid_}.",
            ingested_format="transcript",
            extra_metadata={"source_item_type": "meeting_transcript"},
            source_date=at.isoformat(),
        )
    assert written
    return uri


async def _decision(ns: str, uri: str) -> str:
    """The extractor's decision mined from the transcript at `uri`, with its edge; its
    key."""
    outcome = f"The board approved item {uri.rsplit('/', 2)[-2]}."
    key = await lineage.record_as_extractor(
        ORG, ns, f"knowledge:{ns}/{uri}#Board", f"board item of {uri}", outcome
    )
    origin = {"source_kind": "recording", "source_item_type": "meeting_transcript"}
    await lineage.record_mined(ORG, ns, key, ns, uri, "Board", outcome, origin)
    return key


async def _cascaded(ns: str, key: str) -> dict[str, dict[str, Any]]:
    """The namespace's edges by key once the cascade, as the lineage worker runs it, has
    acted on `key`'s document."""
    from server.memory.app import decision_cascade

    edges: dict[str, dict[str, Any]] = {}
    for _ in range(30):
        await lineage.projected(ORG, ns)
        await decision_cascade.cascade_namespace(ORG, ns, [ns], Counter())
        edges = {e["memory_key"]: e for e in await lineage.edges(ORG, namespace=ns)}
        if edges[key]["state"] != "live":
            break
    return edges


@pytest.fixture
def zoom(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Zoom's answers by instance uuid, in this process."""
    from server.clients import recording
    from server.knowledge.app import sources as source_ops

    answers: dict[str, Any] = {}
    asked: list[str] = []

    async def zoom_token(credential: str) -> recording.ZoomToken:
        return recording.ZoomToken("tok", frozenset())

    async def zoom_instances(token: str, meeting_id: str) -> list[dict[str, Any]]:
        return [{"uuid": u} for u in answers]

    async def recording_state(token: str, uuid_: str) -> str:
        asked.append(uuid_)
        found = answers[uuid_]
        if isinstance(found, Exception):
            raise found
        return str(found)

    monkeypatch.setattr(recording, "zoom_token", zoom_token)
    monkeypatch.setattr(recording, "zoom_instances", zoom_instances)
    monkeypatch.setattr(recording, "recording_state", recording_state)
    monkeypatch.setattr(source_ops, "credential_of", lambda src, warn=True: '{"k": "v"}')
    return {"answers": answers, "asked": asked}


async def _start(
    url: str, token: str, ns: str, monkeypatch: pytest.MonkeyPatch
) -> tuple[int, dict[str, Any]]:
    """`start_store_check`: (status, answer or refusal detail). Over HTTP; a server whose
    source syncing is off answers `sync_off`, and then the op runs in this process with
    syncing on."""
    from server.core.errors import LoomServerError
    from server.knowledge.api.models_sources import KnowledgeSourceSetRetentionInput
    from server.knowledge.app import source_controls
    from server.settings import settings

    at = {"org": ORG, "namespace": ns, "name": NAME}
    over_http = _post(url, token, OP, {**at, "start_store_check": True})
    answer = over_http.json()
    detail = answer.get("detail", answer)
    if over_http.status_code != 422 or detail.get("reason") != "sync_off":
        return over_http.status_code, detail
    monkeypatch.setattr(settings, "knowledge_source_sync_enabled", True)
    body = KnowledgeSourceSetRetentionInput(**at, start_store_check=True)
    try:
        out = await source_controls.handle_knowledge_source_set_retention(body)
    except LoomServerError as e:
        return e.status_code, {**e.extra}
    return 200, out.model_dump(mode="json")


@pytest.mark.asyncio
async def test_a_store_check_turns_on_deleting_what_zoom_deleted(
    control_plane_url: str,
    ch_client: Any,
    mint_test_token: Any,
    zoom: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.clients import recording
    from server.core.ch import get_client
    from server.knowledge.workers import source_governance as governance
    from server.knowledge.workers import store_check as worker

    ns = f"sc-{uuid.uuid4().hex[:8]}"
    url = control_plane_url
    admin = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"], subject="ana@acme.com")
    viewer = mint_test_token(org=ORG, namespaces=[ns], roles=["viewer"], subject="vic@acme.com")
    at = {"org": ORG, "namespace": ns, "name": NAME}
    _seed(ch_client, ns, str(uuid.uuid4()))
    await get_client().connect()
    old = datetime.now(UTC) - timedelta(days=400)  # long past Zoom's listing window
    kept = await _write(ns, f"kept-{ns}", old)
    gone = await _write(ns, f"gone-{ns}", old)
    refused = await _write(ns, f"refused-{ns}", old)
    zoom["answers"].update(
        {
            f"kept-{ns}": "present",
            f"gone-{ns}": "not_found",
            f"refused-{ns}": recording.CredentialRefused("not this account's", status=403),
        }
    )
    gone_decision = await _decision(ns, gone)
    refused_decision = await _decision(ns, refused)

    # Without a finished check, turning it on starts nothing.
    first = _post(url, admin, OP, {**at, "follow_store": True, "dry_run": True})
    assert first.status_code == 200, first.text[:300]
    assert first.json()["store_check"]["state"] == "none"
    assert first.json()["would_delete"] is None
    required = _post(url, admin, OP, {**at, "follow_store": True})
    assert required.status_code == 409, required.text[:300]
    assert required.json()["detail"]["reason"] == "store_check_required"
    # Only an admin starts a check; a server with syncing off says why it can't.
    assert _post(url, viewer, OP, {**at, "start_store_check": True}).status_code == 403
    status, started = await _start(url, admin, ns, monkeypatch)
    assert status == 200, started
    assert (started["store_check"]["state"], started["store_check"]["total"]) == ("running", 3)

    deadline = time.monotonic() + 60
    shown: dict[str, Any] = {}
    while time.monotonic() < deadline:
        await worker.run_pass()
        shown = _post(url, admin, "knowledge.source.inspect", at).json()["store_check"]
        if shown["state"] != "running":
            break
    assert shown["state"] == "done", shown
    assert (shown["checked"], shown["missing_at_store"]) == (3, 1)
    assert shown["usable_until"] and sorted(zoom["asked"]) == sorted(zoom["answers"])
    viewed = _post(url, viewer, "knowledge.source.inspect", at).json()
    assert viewed.get("store_check") is None and viewed["follow_store"] is False

    preview = _post(url, admin, OP, {**at, "follow_store": True, "dry_run": True})
    assert preview.status_code == 200, preview.text[:300]
    would = preview.json()["would_delete"]
    assert would["documents"] == 1 and len(would["preview_sha256"]) == 64
    assert would["decisions_deleted"] == 1
    assert would["store_check"]["state"] == "done"
    confirm = {**at, "follow_store": True, "confirm": NAME}
    opened = _post(url, admin, OP, {**confirm, "preview_sha256": would["preview_sha256"]})
    assert opened.status_code == 200, opened.text[:300]
    change = opened.json()["pending_change"]
    assert change["cause"] == "store_check" and change["documents"] == 1
    assert opened.json()["follow_store"] is False  # on once the hour has passed

    # A new check would cancel what the pending change is bound to.
    status, busy = await _start(url, admin, ns, monkeypatch)
    assert (status, busy["reason"]) == (409, "change_pending"), busy

    _due_now(ch_client, ns, change["id"])
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and _live(url, admin, ns, gone):
        await governance.run_pass()
    assert not _live(url, admin, ns, gone)
    assert _live(url, admin, ns, kept) and _live(url, admin, ns, refused)
    edges = await _cascaded(ns, gone_decision)
    gone_edge = edges[gone_decision]
    assert (gone_edge["state"], gone_edge["cause"]) == ("deleted", "store_deleted")
    assert edges[refused_decision]["state"] == "live"
    assert set(await lineage.rows(ORG, ns)) == {refused_decision}
    after = _post(url, admin, "knowledge.source.inspect", at).json()
    assert (after["follow_store"], after["pending_changes"]) == (True, [])
    # A source that follows the store takes no check: its sweeps ask Zoom.
    status, following = await _start(url, admin, ns, monkeypatch)
    assert (status, following["reason"]) == (422, "follow_store_on"), following

    off = _post(url, admin, OP, {**at, "follow_store": False})
    assert off.status_code == 200 and off.json()["follow_store"] is False
