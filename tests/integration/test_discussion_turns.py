"""Turn maps on the real schema: a Zoom-shaped transcript written through the sync's
discussion write keeps its text byte for byte and a map at the revision it landed as,
with every column as the map holds it and the item time as its source date;
`knowledge.get include_turns` pages its 450 turns, each range one paragraph of the text,
and serves participant emails to admins only; the erasure steps delete a namespace's maps
and a user's whole keys, leaving no row the census counts.

A defect these fail on: a column the table refuses or reads back changed (a NULL time, a
NaN confidence, a tuple of the low-confidence spans), a map written at another revision
than the row's, a page that repeats or skips a turn, a range counted in UTF-8 bytes, an
email served to a viewer, and an erasure step whose statement the table refuses.

Skips without LOOM_BASE_URL and LOOM_CH_HOST; the Postgres case runs in the
`integration-postgres` job.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from server.core import pg
from server.erasure.store import census as erasure_census
from server.erasure.store import steps_discussion_turns as turn_steps
from server.knowledge.app import discussion_writes
from server.knowledge.app.source_sync_recording import listing_meta
from server.knowledge.domain.discussion import DiscussionItem, Participant, TurnMap
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.domain.transcripts import Entry, recording_turn_map
from server.knowledge.store import discussion_turns, documents
from server.knowledge.store.documents import DocumentRow
from server.memory.domain.provenance import pipeline_actor
from tests.integration._in_process import run
from tests.integration._resources import unique_org

START = datetime(2026, 11, 3, 14, 0, tzinfo=UTC)
TURNS = 450
ANA = Participant("Ana Ruiz", "ana@acme.com", "zoom-user-1")


def _entries() -> list[Entry]:
    """A turn every two seconds, the speakers taking turns: 450 turns in three 5-minute
    sections, with an emoji in each of Ben's so a range counted in bytes drifts."""
    return [
        Entry(2.0 * n, 2.0 * n + 1.5, ("Ana Ruiz", "Ben")[n % 2], f"point {n} 👋 of the review")
        for n in range(TURNS)
    ]


def _listed(meeting: str) -> dict[str, Any]:
    return {
        "id": f"rec-{meeting}",
        "name": f"Meeting {meeting} 2026-11-03",
        "modifiedTime": "2026-11-03T14:00:00Z",
        "uri": f"https://api.zoom.us/v2/meetings/{meeting}/recordings",
        "meeting_id": meeting,
    }


async def _write_recording(org: str, ns: str, f: dict[str, Any]) -> tuple[DocumentRow, TurnMap]:
    """Write the transcript as a recording source's sync pass does; its stored row and map."""
    text, tm = recording_turn_map(
        _entries(), recording_start=START, item_time=START, participants=(ANA,)
    )
    src = KnowledgeSource(
        org=org, namespace=ns, name="calls", kind="recording", source_id=str(uuid.uuid4())
    )
    item = DiscussionItem(listing_meta(f), f["name"], text, tm, {})
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await discussion_writes.write_item(src, f, item, ingested_format="transcript")
    doc = await documents.get_one(org, ns, f["uri"])
    assert doc is not None and doc.content == text
    key = (ns, doc.source_uri, doc.revision)
    stored = (await discussion_turns.turn_maps_many(org, [key])).get(key)
    assert stored == tm, "the map reads back as it was written, at the row's revision"
    return doc, tm


def _post(url: str, token: str, op: str, body: dict[str, Any]) -> dict[str, Any]:
    r = httpx.post(
        f"{url}/v1/{op}", json=body, headers={"Authorization": f"Bearer {token}"}, timeout=120
    )
    assert r.status_code == 200, f"{op}: {r.status_code} {r.text[:300]}"
    return r.json()


def test_a_recording_keeps_its_turn_map_and_knowledge_get_pages_it(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, ns = unique_org("turn-maps"), f"tm-{uuid.uuid4().hex[:8]}"
    f = _listed(uuid.uuid4().hex[:10])
    doc, tm = run(lambda: _write_recording(org, ns, f))

    [row] = ch_client.query(
        "SELECT org, namespace, agent, user_id, session_id, source_uri, revision,"
        " toString(doc_id) AS doc_id, participant_emails, speaker_keys"
        " FROM loom.discussion_turns FINAL WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": org, "ns": ns},
    ).named_results()
    assert row == {
        "org": org,
        "namespace": ns,
        "agent": doc.agent,
        "user_id": doc.user_id,
        "session_id": doc.session_id,
        "source_uri": f["uri"],
        "revision": doc.revision,
        "doc_id": doc.doc_id,
        "participant_emails": ["ana@acme.com"],
        "speaker_keys": ["email:ana@acme.com", "name:ana ruiz", "name:ben"],
    }

    at = {"org": org, "namespace": ns, "source_uri": f["uri"]}
    admin = mint_test_token(org=org, namespaces=[ns], roles=["admin"], subject="ada")
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="vic")
    plain = _post(control_plane_url, viewer, "knowledge.get", at)
    assert datetime.fromisoformat(plain["source_modified_at"]) == START
    assert plain["discussion"]["turns"] == [] and plain["discussion"]["time_precision"] == "turn"
    assert plain["discussion"]["participants"] == [{"name": "Ana Ruiz", "email": None}]

    content, paragraphs = plain["content"], set(plain["content"].split("\n\n"))
    seen: list[dict[str, Any]] = []
    cursor: str | None = None
    for size in (200, 200, 50):
        body = {**at, "include_turns": True, **({"turns_cursor": cursor} if cursor else {})}
        page = _post(control_plane_url, admin, "knowledge.get", body)["discussion"]
        assert len(page["turns"]) == size
        assert page["participants"] == [{"name": "Ana Ruiz", "email": "ana@acme.com"}]
        seen += page["turns"]
        cursor = page["next_turns_cursor"]
    assert cursor is None
    assert [t["turn_id"] for t in seen] == list(range(1, TURNS + 1))
    for t, want in zip(seen, tm.turns, strict=True):
        assert content[t["char_start"] : t["char_end"]] in paragraphs
        assert (t["offset_start_ms"], t["recording_file"]) == (want.offset_start_ms, 1)
        assert datetime.fromisoformat(t["said_at"]) == want.said_at


def _doc(org: str, ns: str, uri: str, user_id: str) -> DocumentRow:
    return DocumentRow(
        org=org,
        namespace=ns,
        source_uri=uri,
        doc_id=str(uuid.uuid4()),
        content="Ana Ruiz: hello",
        version=1,
        revision=1,
        ingested_at=START,
        user_id=user_id,
    )


def test_erasure_deletes_a_namespaces_maps_and_a_users_whole_keys(ch_client: Any) -> None:
    org, user = unique_org("turn-erase"), f"u{uuid.uuid4().hex[:6]}"
    ns, other = f"te-{uuid.uuid4().hex[:6]}", f"te-{uuid.uuid4().hex[:6]}"
    _, tm = recording_turn_map(_entries()[:4], recording_start=START, item_time=START)
    uploads = _doc(org, ns, "calls/upload.md", user)
    own = _doc(org, ns, "calls/team.md", "-")
    elsewhere = _doc(org, other, "calls/team.md", "-")

    def keys() -> set[tuple[str, str]]:
        rows = ch_client.query(
            "SELECT namespace, source_uri FROM loom.discussion_turns WHERE org = {org:String}",
            parameters={"org": org},
        ).result_rows
        return {(str(n), str(u)) for n, u in rows}

    async def residue(scope_type: str, scope: str) -> int:
        spellings = [scope] if scope_type == "user" else None
        found = await erasure_census.table_residue(org, scope_type, scope, spellings=spellings)
        return found[discussion_turns.TABLE]

    async def by_user() -> tuple[int, int]:
        # two versions of the uploader's key: a key goes whole
        await discussion_turns.write_turn_maps([(uploads, tm), (own, tm), (elsewhere, tm)])
        await discussion_turns.write_turn_maps([(uploads, tm)])
        return await turn_steps.delete_by_user(org, [user]), await residue("user", user)

    assert run(by_user) == (2, 0)
    assert keys() == {(ns, "calls/team.md"), (other, "calls/team.md")}

    async def by_namespace() -> tuple[int, int]:
        return await turn_steps.delete_by_namespace(org, ns), await residue("namespace", ns)

    assert run(by_namespace) == (1, 0)
    assert keys() == {(other, "calls/team.md")}


def test_a_postgres_authority_write_keeps_its_turn_map(ch_client: Any) -> None:
    """Under the Postgres authority the row commits there and is published to
    ClickHouse; the map follows the commit, at the revision the commit took."""
    if not pg.enabled():
        pytest.skip("runs under the Postgres authority (the integration-postgres job)")
    org, ns = unique_org("turn-maps-pg"), f"tmp-{uuid.uuid4().hex[:8]}"
    doc, _ = run(lambda: _write_recording(org, ns, _listed(uuid.uuid4().hex[:10])))
    [(revision,)] = ch_client.query(
        "SELECT revision FROM loom.discussion_turns FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": org, "ns": ns},
    ).result_rows
    assert revision == doc.revision
