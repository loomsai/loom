"""Turn maps on the real schema: a Zoom-shaped transcript written through the sync's
discussion write keeps its text byte for byte and a map at the revision it landed as,
with every column as the map holds it and the item time as its source date;
`knowledge.get include_turns` pages its 450 turns, each range one paragraph of the text,
and serves participant emails to admins only; a Slack alert carried only by an attachment
is found by a word of its fields and served with its turn marked a bot's; the erasure
steps delete a namespace's maps and a user's whole keys, leaving no row the census counts.

A defect these fail on: a column the table refuses or reads back changed (a NULL time, a
NaN confidence, a tuple of the low-confidence spans, an author kind), a map written at
another revision than the row's, a page that repeats or skips a turn, a range counted in
UTF-8 bytes, an email served to a viewer, an attachment left out of the text, and an
erasure step whose statement the table refuses.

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
from server.knowledge.domain import slack
from server.knowledge.domain.discussion import DiscussionItem, Participant, TurnMap
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.domain.transcripts import Entry, recording_turn_map
from server.knowledge.store import discussion_turns, documents
from server.knowledge.store.documents import DocumentRow
from server.memory.domain.provenance import pipeline_actor
from tests.integration import _speakers
from tests.integration._in_process import stores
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


async def test_a_recording_keeps_its_turn_map_and_knowledge_get_pages_it(
    control_plane_url: str, mint_test_token: Callable[..., str], ch_client: Any
) -> None:
    org, ns = unique_org("turn-maps"), f"tm-{uuid.uuid4().hex[:8]}"
    f = _listed(uuid.uuid4().hex[:10])
    async with stores():
        doc, tm = await _write_recording(org, ns, f)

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


TEAM, CID, MEMBER = "T0123ABCD", "C0123ABCD", "U0123ABCD"
TICKET = "abc-123-x"


async def _write_alert(org: str, ns: str) -> str:
    """A thread a monitoring app started with no text, its words in an attachment, and a
    person's reply, written as the Slack sync writes it; its address."""
    at = datetime(2026, 12, 3, 14, 2, tzinfo=UTC)
    ts = slack.ts_of(at)
    alert = {
        "type": "message",
        "ts": ts,
        "thread_ts": ts,
        "subtype": "bot_message",
        "bot_id": "B0123ALRT",
        "bot_profile": {"name": "Monitor"},
        "text": "",
        "attachments": [
            {
                "fallback": "Disk usage high on db-1",
                "title": "Disk usage high",
                "text": "Volume /data is at 91%",
                "fields": [
                    {"title": "Host", "value": "db-1"},
                    {"title": "Ticket", "value": TICKET},
                ],
            }
        ],
    }
    reply = {"type": "message", "ts": slack.ts_of(at.replace(minute=9)), "thread_ts": ts}
    reply |= {"user": MEMBER, "text": "looking into it"}
    return await _speakers.rendered_thread(
        _speakers.source(org, ns, "chat", "slack"),
        [alert, reply],
        {MEMBER: slack.Person(MEMBER, "Ana Lima")},
        team=TEAM,
        channel=CID,
        channel_name="ops",
    )


async def test_an_alert_carried_by_an_attachment_is_found_and_marked_a_bot_s(
    control_plane_url: str, mint_test_token: Callable[..., str]
) -> None:
    """Fails when an attachment's words are left out of a message with no text, when a
    whole-identifier search misses its field or matches a part of it, or when a bot's
    turn is served without saying so."""
    org, ns = unique_org("turn-authors"), f"ta-{uuid.uuid4().hex[:8]}"
    async with stores():
        uri = await _write_alert(org, ns)
    viewer = mint_test_token(org=org, namespaces=[ns], roles=["viewer"], subject="vic")
    scope = {"org": org, "namespace": ns}
    search = {**scope, "query": "", "namespace_scope": "this", "search_mode": "lexical"}
    search |= {"order": "recent", "contains_whole": True}
    found = _post(control_plane_url, viewer, "knowledge.search", {**search, "contains": TICKET})
    [hit] = [h for h in found["results"] if h["source_uri"] == uri]
    assert hit["discussion"]["turns"][0]["author_kind"] == "bot"
    part = _post(control_plane_url, viewer, "knowledge.search", {**search, "contains": "abc-123"})
    assert part["results"] == [], "a part of the identifier finds nothing"

    got = _post(
        control_plane_url,
        viewer,
        "knowledge.get",
        {**scope, "source_uri": uri, "include_turns": True},
    )
    assert (
        "Monitor (14:02 UTC): Disk usage high\nVolume /data is at 91%\nHost: db-1\n"
        in (got["content"])
    )
    assert f"Ticket: {TICKET}" in got["content"] and "Disk usage high on db-1" not in got["content"]
    turns = got["discussion"]["turns"]
    assert [(t["speaker"], t["author_kind"]) for t in turns] == [
        ("Monitor", "bot"),
        ("Ana Lima", "person"),
    ]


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


async def test_erasure_deletes_a_namespaces_maps_and_a_users_whole_keys(ch_client: Any) -> None:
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

    async with stores():
        assert await by_user() == (2, 0)
    assert keys() == {(ns, "calls/team.md"), (other, "calls/team.md")}

    async def by_namespace() -> tuple[int, int]:
        return await turn_steps.delete_by_namespace(org, ns), await residue("namespace", ns)

    async with stores():
        assert await by_namespace() == (1, 0)
    assert keys() == {(other, "calls/team.md")}


async def test_a_postgres_authority_write_keeps_its_turn_map(ch_client: Any) -> None:
    """Under the Postgres authority the row commits there and is published to
    ClickHouse; the map follows the commit, at the revision the commit took."""
    if not pg.enabled():
        pytest.skip("runs under the Postgres authority (the integration-postgres job)")
    org, ns = unique_org("turn-maps-pg"), f"tmp-{uuid.uuid4().hex[:8]}"
    async with stores():
        doc, _ = await _write_recording(org, ns, _listed(uuid.uuid4().hex[:10]))
    [(revision,)] = ch_client.query(
        "SELECT revision FROM loom.discussion_turns FINAL"
        " WHERE org = {org:String} AND namespace = {ns:String}",
        parameters={"org": org, "ns": ns},
    ).result_rows
    assert revision == doc.revision
