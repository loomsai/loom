"""An exclusion rule by length against a running server and a real ClickHouse: its dry run
counts the short transcripts from their stored length, the SDK CLI's dry run answers the
same counts with a hash the confirm takes, the governance pass then deletes exactly the
previewed transcripts, a new short transcript is kept out at write while a long one is
written, and an admin of another namespace neither previews nor changes the source's
rules. The transcripts are written in-process as the sync worker writes them, and the
pass runs in-process (`knowledge_source_governance`'s `run_pass`)."""

from __future__ import annotations

import asyncio
import json
import os
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from tests.integration.test_source_rules import NAME, OP, ORG, _due_now, _live, _post, _seed

SHORT = "Speaker 1: noted."
LONG = "Speaker 1: " + "the board reviewed the quarterly plan in detail. " * 4
RULE = {"kind": "min_length", "value": {"chars": "100"}}


async def _write(ns: str, uri: str, text: str) -> bool:
    """One transcript as a recording turn writes it."""
    from server.knowledge.app import source_sync
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.knowledge.store import sources as store
    from server.memory.domain.provenance import pipeline_actor

    src = await store.get_source(ORG, ns, NAME)
    assert src is not None
    at = datetime.now(UTC) - timedelta(days=2)
    item = {"id": uri.rsplit("/", 1)[-1], "name": uri, "modifiedTime": at.isoformat()}
    with pipeline_actor(SYNC_WORKER_ACTOR):
        written = await source_sync.write_document(
            src,
            item,
            uri,
            text,
            ingested_format="transcript",
            extra_metadata={"source_item_type": "meeting_transcript"},
            source_date=at.isoformat(),
        )
    return bool(written)


async def _cli_dry_run(
    url: str, token: str, ns: str, monkeypatch: pytest.MonkeyPatch, tmp: Path, capsys: Any
) -> dict[str, Any]:
    """`loom sources rules add --min-length 100 --dry-run --json` as the admin: its answer."""
    from loom import cli

    monkeypatch.delenv("LOOM_PROFILE", raising=False)
    monkeypatch.setenv("LOOM_API_KEY", token)
    monkeypatch.setattr("loom.credentials.CREDENTIALS_FILE", tmp / "credentials")
    monkeypatch.setattr("loom.transport.TOKEN_FILE", tmp / "token")
    capsys.readouterr()
    argv = ["sources", "rules", "add", "--server", url, "--org", ORG, "--namespace", ns]
    argv += ["--name", NAME, "--min-length", "100", "--dry-run", "--json"]
    assert await asyncio.to_thread(cli.main, argv, "loom") == 0
    return dict(json.loads(capsys.readouterr().out))


@pytest.mark.asyncio
async def test_a_length_rule_deletes_what_its_preview_counted_and_keeps_short_writes_out(
    control_plane_url: str,
    ch_client: Any,
    mint_test_token: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: Any,
) -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client
    from server.knowledge.app import source_gate
    from server.knowledge.store import sources as store
    from server.knowledge.workers import source_governance as worker

    ns = f"srk-{uuid.uuid4().hex[:8]}"
    url = control_plane_url
    admin = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"], subject="ana@acme.com")
    foreign = mint_test_token(
        org=ORG, namespaces=[f"{ns}-other"], roles=["admin"], subject="eve@acme.com"
    )
    at = {"org": ORG, "namespace": ns, "name": NAME}
    _seed(ch_client, ns, str(uuid.uuid4()))
    base = f"https://acme.zoom.us/rec/{ns}"
    short = [f"{base}/short-{n}" for n in range(3)]
    long = [f"{base}/long-{n}" for n in range(4)]
    await get_client().connect()
    for uri in short:
        assert await _write(ns, uri, SHORT)
    for uri in long:
        assert await _write(ns, uri, LONG)

    # An admin of another namespace neither previews nor adds the rule: the namespace gate
    # refuses it before any source is read, whether or not the source exists.
    absent = {**at, "name": "absent", "add": [RULE], "dry_run": True}
    for body in ({**at, "add": [RULE], "dry_run": True}, {**at, "add": [RULE]}, absent):
        refused = _post(url, foreign, OP, body)
        assert refused.status_code == 403, refused.text[:300]
    assert _post(url, admin, "knowledge.source.inspect", at).json()["rules"] == []

    preview = _post(url, admin, OP, {**at, "add": [RULE], "dry_run": True})
    assert preview.status_code == 200, preview.text[:300]
    [first] = preview.json()["previews"]
    assert (first["kind"], first["matches"]) == ("min_length", 3)
    assert {s["title"] for s in first["sample"]} == set(short)
    assert {(s["matched_field"], s["matched_text"]) for s in first["sample"]} == {
        ("length", str(len(SHORT)))
    }
    assert preview.json()["would_delete"]["documents"] == 3

    # The SDK CLI's dry run counts the same, and its hash confirms the rule.
    answer = await _cli_dry_run(url, admin, ns, monkeypatch, tmp_path, capsys)
    assert answer["previews"][0]["matches"] == 3 and answer["would_delete"]["documents"] == 3
    sha = answer["would_delete"]["preview_sha256"]
    done = _post(url, admin, OP, {**at, "add": [RULE], "confirm": NAME, "preview_sha256": sha})
    assert done.status_code == 200, done.text[:300]
    [rule] = done.json()["rules"]
    [change] = done.json()["pending_changes"]
    assert (rule["kind"], rule["value"], change["documents"]) == ("min_length", {"chars": "100"}, 3)

    # Due: the pass deletes the previewed transcripts and no other.
    _due_now(ch_client, ns, change["id"])
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and any(_live(url, admin, ns, uri) for uri in short):
        await worker.run_pass()
    assert not any(_live(url, admin, ns, uri) for uri in short)
    assert all(_live(url, admin, ns, uri) for uri in long)

    # In a turn's gate, a new short transcript is read and kept out at write.
    src = await store.get_source(ORG, ns, NAME)
    assert src is not None
    gate = await source_gate.open_gate(src, {})
    with source_gate.bound(gate):
        assert not await _write(ns, f"{base}/short-new", SHORT)
        assert await _write(ns, f"{base}/long-new", LONG)
    assert list(gate.kept_now[rule["rule_id"]]) == ["short-new"]
    assert not _live(url, admin, ns, f"{base}/short-new")
    assert _live(url, admin, ns, f"{base}/long-new")
