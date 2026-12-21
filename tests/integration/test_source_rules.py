"""A source's exclusion rules against a running server and a real ClickHouse: a meeting
rule is previewed, refused without the source's name or with a stale hash, confirmed as
a pending change a viewer sees without the rule's value, cancelled (which removes the
rule), confirmed again and applied by the governance pass, which deletes the series'
transcripts for good and leaves the rest; removing the rule needs the name; a `document`
rule deletes its copy at once; a profile row in the rules table is no rule, moves no
rules version and blocks no sync. A `document` rule records its reason and requester,
and the purge then deletes every version of its copy. What a sync turn keeps out before a
fetch is tests/unit/test_source_gate.py's.
The transcripts are written in-process as the sync worker writes them, and the pass runs
in-process (`knowledge_source_governance`'s `run_pass`)."""

from __future__ import annotations

import json
import os
import time
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

ORG = unique_org("src-rules")
NAME = "board-calls"
OP = "knowledge.source.set_rules"
SERIES = "84512345678"
OTHER = "84599999999"


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=60
    )


def _seed(ch_client: Any, ns: str, source_id: str) -> None:
    """A recording source, as an add stores it (an add needs a reachable store)."""
    config = {"provider": "zoom", "ids": [SERIES, OTHER]}
    ch_client.insert(
        "loom.knowledge_sources",
        [[ORG, ns, NAME, source_id, "recording", json.dumps(config), "not-sealed", "ana", True]],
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
        ],
    )


async def _write(ns: str, uri: str, meeting_id: str, at: datetime) -> bool:
    """One transcript of `meeting_id` as a recording turn writes it, outside a turn's gate."""
    from server.knowledge.app import source_sync
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.knowledge.store import sources as store
    from server.memory.domain.provenance import pipeline_actor

    src = await store.get_source(ORG, ns, NAME)
    assert src is not None
    item = {"id": uri.rsplit("/", 1)[-1], "name": uri, "modifiedTime": at.isoformat()}
    with pipeline_actor(SYNC_WORKER_ACTOR):
        written = await source_sync.write_document(
            src,
            item,
            uri,
            f"Speaker 1: the board reviewed item {uri}.",
            ingested_format="transcript",
            extra_metadata={
                "source_item_type": "meeting_transcript",
                "source_meeting_id": meeting_id,
            },
            source_date=at.isoformat(),
        )
    return bool(written)


def _live(url: str, token: str, ns: str, uri: str) -> bool:
    got = _post(url, token, "knowledge.get", {"org": ORG, "namespace": ns, "source_uri": uri})
    assert got.status_code == 200, got.text[:300]
    body = got.json()
    return bool(body.get("found")) and not body.get("superseded")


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


def _confirmed(url: str, token: str, at: dict[str, Any], add: list[dict[str, Any]]) -> Any:
    """A dry run, then its confirm with the source's name and the hash."""
    preview = _post(url, token, OP, {**at, "add": add, "dry_run": True})
    assert preview.status_code == 200, preview.text[:300]
    sha = preview.json()["would_delete"]["preview_sha256"]
    done = _post(url, token, OP, {**at, "add": add, "confirm": NAME, "preview_sha256": sha})
    assert done.status_code == 200, done.text[:300]
    return done.json()


@pytest.mark.asyncio
async def test_a_meeting_rule_is_previewed_confirmed_cancelled_applied_and_removed(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client
    from server.knowledge.workers import source_governance as worker

    ns = f"srr-{uuid.uuid4().hex[:8]}"
    url = control_plane_url
    admin = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"], subject="ana@acme.com")
    viewer = mint_test_token(org=ORG, namespaces=[ns], roles=["viewer"], subject="vic@acme.com")
    at = {"org": ORG, "namespace": ns, "name": NAME}
    _seed(ch_client, ns, str(uuid.uuid4()))
    now = datetime.now(UTC)
    series = [f"https://acme.zoom.us/rec/{ns}/board-{n}" for n in range(2)]
    other = f"https://acme.zoom.us/rec/{ns}/standup"
    await get_client().connect()
    for uri in series:
        assert await _write(ns, uri, SERIES, now - timedelta(days=3))
    assert await _write(ns, other, OTHER, now - timedelta(days=3))
    add = [{"kind": "meeting", "value": {"meeting_id": SERIES}}]

    # Only an admin changes a source's rules.
    refused = _post(url, viewer, OP, {**at, "add": add, "dry_run": True})
    assert refused.status_code == 403, refused.text[:300]

    preview = _post(url, admin, OP, {**at, "add": add, "dry_run": True})
    assert preview.status_code == 200, preview.text[:300]
    [first] = preview.json()["previews"]
    assert (first["kind"], first["matches"], len(first["sample"])) == ("meeting", 2, 2)
    would = preview.json()["would_delete"]
    assert would["documents"] == 2 and len(would["preview_sha256"]) == 64
    assert preview.json()["changed"] is False and preview.json()["rules"] == []

    unnamed = _post(url, admin, OP, {**at, "add": add})
    assert unnamed.status_code == 422, unnamed.text[:300]
    assert unnamed.json()["detail"]["code"] == "CONFIRM_REQUIRED"
    stale = _post(url, admin, OP, {**at, "add": add, "confirm": NAME, "preview_sha256": "0" * 64})
    assert stale.status_code == 409, stale.text[:300]
    assert stale.json()["detail"]["reason"] == "preview_stale"

    opened = _post(
        url,
        admin,
        OP,
        {**at, "add": add, "confirm": NAME, "preview_sha256": would["preview_sha256"]},
    )
    assert opened.status_code == 200, opened.text[:300]
    [rule] = opened.json()["rules"]
    [change] = opened.json()["pending_changes"]
    assert rule["rule_id"] == "r_1" and rule["pending_change"] == change["id"]
    assert change["cause"] == "rule:r_1" and change["documents"] == 2
    assert opened.json()["previews"][0]["rule_id"] == "r_1"

    # A viewer reads how many rules there are, never their values.
    listed = _post(url, viewer, "knowledge.source.list", {"org": ORG, "namespace": ns})
    [seen] = [s for s in listed.json()["sources"] if s["name"] == NAME]
    assert seen["rule_counts"] == {"meeting": 1} and seen.get("rules") is None
    shown = _post(url, admin, "knowledge.source.inspect", at).json()
    assert [(r["rule_id"], r["value"]) for r in shown["rules"]] == [("r_1", {"meeting_id": SERIES})]

    # Stopping the deletion removes the rule and deletes nothing.
    cancelled = _post(url, admin, OP, {**at, "cancel_pending": change["id"]})
    assert cancelled.status_code == 200, cancelled.text[:300]
    assert cancelled.json()["removed"] and cancelled.json()["rules"] == []
    assert all(_live(url, admin, ns, uri) for uri in series)

    # Confirmed again, and due: the pass deletes the series' transcripts and no other.
    again = _confirmed(url, admin, at, add)
    [rule] = again["rules"]
    assert rule["rule_id"] == "r_2"  # an id is never reused
    _due_now(ch_client, ns, again["pending_changes"][0]["id"])
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and any(_live(url, admin, ns, uri) for uri in series):
        await worker.run_pass()
    assert not any(_live(url, admin, ns, uri) for uri in series)
    assert _live(url, admin, ns, other)

    # Removing the rule needs the source's name; its dry run counts what comes back.
    unconfirmed = _post(url, admin, OP, {**at, "remove": ["r_2"]})
    assert unconfirmed.status_code == 422, unconfirmed.text[:300]
    assert unconfirmed.json()["detail"]["code"] == "CONFIRM_REQUIRED"
    counted = _post(url, admin, OP, {**at, "remove": ["r_2"], "dry_run": True})
    assert counted.status_code == 200 and counted.json()["returns_now_exact"] is True
    removed = _post(url, admin, OP, {**at, "remove": ["r_2"], "confirm": NAME})
    assert removed.status_code == 200, removed.text[:300]
    assert removed.json()["rules"] == [] and removed.json()["removed"]
    missing = _post(url, admin, OP, {**at, "remove": ["r_2"], "confirm": NAME})
    assert missing.status_code == 404, missing.text[:300]
    assert missing.json()["detail"]["reason"] == "rule_not_found"


@pytest.mark.asyncio
async def test_a_document_rule_deletes_its_copy_at_once(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client

    ns = f"srr-{uuid.uuid4().hex[:8]}"
    url = control_plane_url
    admin = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"], subject="ana@acme.com")
    at = {"org": ORG, "namespace": ns, "name": NAME}
    _seed(ch_client, ns, str(uuid.uuid4()))
    uri = f"https://acme.zoom.us/rec/{ns}/prep"
    kept = f"https://acme.zoom.us/rec/{ns}/kept"
    await get_client().connect()
    assert await _write(ns, uri, SERIES, datetime.now(UTC) - timedelta(days=2))
    assert await _write(ns, kept, SERIES, datetime.now(UTC) - timedelta(days=2))

    unknown = _post(
        url,
        admin,
        OP,
        {**at, "add": [{"kind": "document", "value": {"address": "nope"}}], "dry_run": True},
    )
    assert unknown.status_code == 422, unknown.text[:300]
    assert unknown.json()["detail"]["reason"] == "unknown_document"

    add = [{"kind": "document", "value": {"address": uri}, "note": "Board prep"}]
    preview = _post(url, admin, OP, {**at, "add": add, "dry_run": True}).json()
    assert preview["previews"][0]["meeting_id"] == SERIES  # the series a client may offer
    done = _confirmed(url, admin, at, add)
    assert done["pending_changes"] == [] and done["would_delete"]["documents"] == 1
    assert done["would_delete"]["preview_sha256"] == ""
    assert not _live(url, admin, ns, uri)
    assert _live(url, admin, ns, kept)
    [rule] = _post(url, admin, "knowledge.source.inspect", at).json()["rules"]
    assert (rule["kind"], rule["note"]) == ("document", "Board prep")
    # The rule records why and who asked: privacy and the caller, as none was sent.
    [(reason, requester)] = ch_client.query(
        "SELECT reason, requester FROM loom.knowledge_source_rules FINAL "
        "WHERE org = {org:String} AND namespace = {ns:String} AND rule_id = {id:String}",
        parameters={"org": ORG, "ns": ns, "id": rule["rule_id"]},
    ).result_rows
    assert reason == "privacy" and requester.endswith("ana@acme.com")

    # The purge then deletes every version of the copy, and a restore answers it is gone.
    from server.knowledge.app import document_removals
    from server.knowledge.workers import document_purge

    records = await document_removals.removals_where(ORG, ns, state="removed", limit=100)
    assert [(r.source_uri, r.kind, r.cause) for r in records] == [(uri, "privacy", "rule")]
    assert await document_purge._purge_batch(ORG, ns, records, "p_rules") == (1, 0, 0)
    [(versions,)] = ch_client.query(
        "SELECT count() FROM loom.documents WHERE org = {org:String} "
        "AND namespace = {ns:String} AND source_uri = {uri:String}",
        parameters={"org": ORG, "ns": ns, "uri": uri},
    ).result_rows
    assert versions == 0
    back = _post(url, admin, "knowledge.restore", {"org": ORG, "namespace": ns, "source_uri": uri})
    assert (back.json()["reason"], back.json()["purge_cause"]) == ("purged", "rule")


@pytest.mark.asyncio
async def test_a_profile_row_is_no_rule_and_blocks_no_sync(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client
    from server.knowledge.app import source_gate, source_rules
    from server.knowledge.domain.source_rules import Rule
    from server.knowledge.store import source_rules as rules_store
    from server.knowledge.store import sources as store

    ns = f"srr-{uuid.uuid4().hex[:8]}"
    url = control_plane_url
    admin = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"], subject="ana@acme.com")
    at = {"org": ORG, "namespace": ns, "name": NAME}
    _seed(ch_client, ns, str(uuid.uuid4()))
    await get_client().connect()
    add = [{"kind": "title_contains", "value": {"text": "budget"}}]
    saved = _post(url, admin, OP, {**at, "add": add})  # no stored match: no confirm
    assert saved.status_code == 200, saved.text[:300]
    src = await store.get_source(ORG, ns, NAME)
    assert src is not None
    version = await source_rules.rules_version(src)

    # A profile row, as the rules table stores one: a JSON value and no match keys.
    profile = Rule(
        "p_reference_x", "reference", {"pattern": "ACME-[0-9]+"}, (), "", "", datetime.now(UTC)
    )
    next_version = await rules_store.rules_next_version(ORG, ns, NAME)
    await rules_store.insert(
        [rules_store.rule_row(src, profile, actor="human:ana@acme.com", version=next_version)]
    )

    assert await source_rules.rules_version(src) == version
    gate = await source_gate.open_gate(src, {})  # raises Blocked on a row it cannot decode
    assert gate.rules is not None and [r.rule_id for r in gate.rules.rules] == ["r_1"]
    shown = _post(url, admin, "knowledge.source.inspect", at).json()
    assert [r["rule_id"] for r in shown["rules"]] == ["r_1"]
    listed = _post(url, admin, "knowledge.source.list", {"org": ORG, "namespace": ns}).json()
    [seen] = [s for s in listed["sources"] if s["name"] == NAME]
    assert seen["rule_counts"] == {"title_contains": 1}
    missing = _post(url, admin, OP, {**at, "remove": ["p_reference_x"], "confirm": NAME})
    assert missing.status_code == 404, missing.text[:300]
    assert missing.json()["detail"]["reason"] == "rule_not_found"


def test_another_orgs_admin_changes_no_rule(control_plane_url: str, mint_test_token: Any) -> None:
    ns = f"srr-{uuid.uuid4().hex[:8]}"
    other = mint_test_token(org=unique_org("src-rules-other"), namespaces=[ns], roles=["admin"])
    add = [{"kind": "title_contains", "value": {"text": "privileged"}}]
    foreign = _post(
        control_plane_url,
        other,
        OP,
        {"org": ORG, "namespace": ns, "name": NAME, "add": add, "dry_run": True},
    )
    assert foreign.status_code in (403, 404), foreign.text[:300]
