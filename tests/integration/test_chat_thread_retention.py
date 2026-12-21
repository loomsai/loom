"""Chat retention against a running server and a real ClickHouse: a thread whose last
message is within retention loses its messages past it, with every earlier version, its
chunks and its vectors, in the governance pass that applies the change; a thread wholly
past retention is removed, and one within it is untouched. The preview counts the thread
it shortens apart from the documents it deletes, and another org's admin learns nothing
of the source. The threads are written in-process as the sync worker writes them, and
the pass runs in-process (`knowledge_source_governance`'s `run_pass`)."""

from __future__ import annotations

import json
import os
import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest

from tests.integration._resources import unique_org

ORG = unique_org("chat-retention")
OTHER_ORG = unique_org("chat-retention-other")
NAME = "design-chat"
OP = "knowledge.source.set_retention"
TEAM, CID = "T0123ABCD", "C0123ABCD"
ANA, BEN = "U0123ABCD", "U0123ABCE"


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> httpx.Response:
    return httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=60
    )


def _seed(ch_client: Any, ns: str) -> None:
    """A Slack source, as an add stores it (an add needs a reachable workspace)."""
    config = {"team_id": TEAM, "channels": [CID]}
    row = [ORG, ns, NAME, str(uuid.uuid4()), "slack", json.dumps(config), "not-sealed", "ana"]
    ch_client.insert(
        "loom.knowledge_sources",
        [[*row, True, "shared"]],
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


async def _thread(ns: str, n: int, days_old: Sequence[float]) -> str:
    """A thread whose messages are `days_old` days old, oldest first, written as the
    sync writes it: its turn map and the metadata a read compares; its address."""
    from server.knowledge.app import discussion_writes
    from server.knowledge.domain import slack
    from server.knowledge.domain.discussion import DiscussionItem
    from server.knowledge.domain.sources import SYNC_WORKER_ACTOR
    from server.knowledge.store import sources as store
    from server.memory.domain.provenance import pipeline_actor

    src = await store.get_source(ORG, ns, NAME)
    assert src is not None
    now = datetime.now(UTC).replace(microsecond=0)
    at = [now - timedelta(days=d, minutes=n) for d in days_old]
    ts = slack.ts_of(at[0])
    messages = [
        {
            "type": "message",
            "ts": slack.ts_of(t),
            "user": (ANA, BEN)[i % 2],
            "text": f"thread {n} message {i}: the export moves to the {i}th milestone",
            "thread_ts": ts,
        }
        for i, t in enumerate(at)
    ]
    people = {ANA: slack.Person(ANA, "Ana Lima"), BEN: slack.Person(BEN, "Ben Ode")}
    rendered = slack.render(
        messages,
        item_type="slack_thread",
        channel_id=CID,
        channel_name="design",
        team_url="https://acme.slack.com/",
        thread_ts=ts,
        people=people,
    )
    assert rendered is not None
    uri = slack.thread_address(TEAM, CID, ts)
    title = slack.thread_title("design", at[0])
    f = {"id": f"{CID}/{ts}", "name": title, "modifiedTime": rendered.last_at.isoformat()}
    meta = slack.rendered_meta(
        rendered,
        item_id=f["id"],
        address=uri,
        title=title,
        channel_id=CID,
        channel_name="design",
        thread_ts=ts,
    )
    metadata = {
        "source_item_type": "slack_thread",
        "source_team_id": TEAM,
        "source_channel_id": CID,
        "source_thread_ts": ts,
        "source_first_message_at": rendered.first_at.isoformat(),
        "source_message_count": rendered.message_count,
        "source_last_message_ts": rendered.message_ts[-1],
        "text_sha256": slack.text_sha256(title, rendered.text),
    }
    item = DiscussionItem(meta, title, rendered.text, rendered.turn_map, metadata)
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await discussion_writes.write_item(
            src, f, item, ingested_format="slack", description="Slack thread in #design"
        )
    return uri


def _get(url: str, token: str, ns: str, uri: str) -> dict[str, Any]:
    got = _post(url, token, "knowledge.get", {"org": ORG, "namespace": ns, "source_uri": uri})
    assert got.status_code == 200, got.text[:300]
    return dict(got.json())


def _live(body: dict[str, Any]) -> bool:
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


@pytest.mark.asyncio
async def test_a_long_lived_thread_loses_its_messages_past_retention_with_every_version(
    control_plane_url: str, ch_client: Any, mint_test_token: Any
) -> None:
    os.environ.get("LOOM_CH_HOST") or pytest.skip("LOOM_CH_HOST not set")
    from server.core.ch import get_client
    from server.knowledge.store import document_purge
    from server.knowledge.workers import source_governance as worker

    ns = f"cr-{uuid.uuid4().hex[:8]}"
    url = control_plane_url
    admin = mint_test_token(org=ORG, namespaces=[ns], roles=["admin"], subject="ana@acme.com")
    stranger = mint_test_token(
        org=OTHER_ORG, namespaces=[ns], roles=["admin"], subject="eve@example.com"
    )
    at = {"org": ORG, "namespace": ns, "name": NAME}
    _seed(ch_client, ns)
    await get_client().connect()
    long_lived = await _thread(ns, 1, [40, 35, 2])
    wholly_past = await _thread(ns, 2, [50, 45])
    young = await _thread(ns, 3, [3, 1])
    before = _get(url, admin, ns, long_lived)
    assert "thread 1 message 0" in before["content"]

    preview = _post(url, admin, OP, {**at, "retention_days": 30, "dry_run": True})
    assert preview.status_code == 200, preview.text[:300]
    would = preview.json()["would_delete"]
    assert (would["documents"], would["by_type"]["slack_thread"]) == (1, 1)
    assert would["shortened"] == 1

    # Another org's admin, naming the same namespace and source, finds no source.
    foreign = {**at, "org": OTHER_ORG, "retention_days": 30, "dry_run": True}
    refused = _post(url, stranger, OP, foreign)
    assert refused.status_code == 404, refused.text[:300]
    assert "shortened" not in refused.text and "would_delete" not in refused.text

    opened = _post(
        url,
        admin,
        OP,
        {**at, "retention_days": 30, "confirm": NAME, "preview_sha256": would["preview_sha256"]},
    )
    assert opened.status_code == 200, opened.text[:300]
    _due_now(ch_client, ns, opened.json()["pending_change"]["id"])

    def done() -> bool:
        body = _get(url, admin, ns, long_lived)
        return not _live(_get(url, admin, ns, wholly_past)) and (
            "thread 1 message 0" not in str(body.get("content"))
        )

    deadline = time.monotonic() + 60
    while time.monotonic() < deadline and not done():
        await worker.run_pass()
    assert done()

    head = _get(url, admin, ns, long_lived)
    assert _live(head)
    assert "thread 1 message 0" not in head["content"]
    assert "thread 1 message 1" not in head["content"]
    assert "thread 1 message 2" in head["content"]
    assert "thread 3 message 0" in _get(url, admin, ns, young)["content"]

    # No version below the head keeps a row in any table: text, chunks, vectors.
    revision = int(head["revision"])
    assert revision >= 2
    residue = await document_purge.residue(
        ORG, ns, [long_lived], below_revision={long_lived: revision}
    )
    assert not any(residue.values()), residue

    audited = _post(
        url,
        admin,
        "audit.list",
        {"org": ORG, "namespace": ns, "event_type": "knowledge.document.rewritten"},
    )
    assert audited.status_code == 200, audited.text[:300]
    (row,) = audited.json()["rows"]
    subject = json.loads(row["subject"]) if isinstance(row["subject"], str) else row["subject"]
    assert (subject["cause"], subject["turns"], subject["retitled"]) == ("retention", 2, False)
    assert "message" not in json.dumps(subject)
