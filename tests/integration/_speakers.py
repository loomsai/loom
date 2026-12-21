"""In-process seeding of the discussion integration cases: a Zoom transcript, a Meet
export and a Slack thread written as their sources' sync passes write them, a Slack thread
rendered from its messages as the Slack sync renders one, and a decision the extractor
holds from a transcript with one located quote.

Every call runs with this process's ClickHouse client connected: inside
`_in_process.stores()` in an async test, or `_in_process.run` from a sync one."""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from server.knowledge.app import discussion_writes
from server.knowledge.app.source_sync_recording import listing_meta
from server.knowledge.domain import slack
from server.knowledge.domain.discussion import DiscussionItem, ItemMeta, Participant, Turn, TurnMap
from server.knowledge.domain.sources import SYNC_WORKER_ACTOR, KnowledgeSource
from server.knowledge.domain.transcripts import (
    Entry,
    drive_export_turn_map,
    recording_turn_map,
    speaker_ref,
)
from server.memory.domain.lineage import Quote
from server.memory.domain.provenance import pipeline_actor
from tests.integration import _lineage

START = datetime(2026, 11, 3, 14, 0, tzinfo=UTC)
_MEET_NOTICE = (
    "*This editable transcript was computer generated and might contain errors. "
    "People can also change the text after it was created.*\n"
)


def source(org: str, namespace: str, name: str, kind: str) -> KnowledgeSource:
    return KnowledgeSource(
        org=org, namespace=namespace, name=name, kind=kind, source_id=str(uuid.uuid4())
    )


async def meeting(
    src: KnowledgeSource,
    title: str,
    lines: Sequence[tuple[str, str]],
    participants: Sequence[Participant] = (),
    *,
    at: datetime = START,
    meeting_id: str = "",
    modified: datetime | None = None,
) -> str:
    """Write a Zoom transcript of `lines` (speaker, words), one every 12 seconds, as a
    recording source's sync pass writes it, with the participants its store listed; its
    address. Speakers take turns, so line n is turn n + 1. `meeting_id` syncs that meeting
    again (the last part of its address), changed at `modified`."""
    meeting_id = meeting_id or uuid.uuid4().hex[:10]
    f = {
        "id": f"rec-{meeting_id}",
        "name": title,
        "modifiedTime": (modified or at).isoformat().replace("+00:00", "Z"),
        "uri": f"https://api.zoom.us/v2/meetings/{meeting_id}/recordings",
        "meeting_id": meeting_id,
    }
    entries = [Entry(12.0 * n, 12.0 * n + 10.0, who, words) for n, (who, words) in enumerate(lines)]
    text, tm = recording_turn_map(
        entries, recording_start=at, item_time=at, participants=participants
    )
    item = DiscussionItem(listing_meta(f), title, text, tm, {})
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await discussion_writes.write_item(src, f, item, ingested_format="transcript")
    return str(f["uri"])


async def meet_export(
    src: KnowledgeSource, title: str, attendees: Sequence[str], lines: Sequence[tuple[str, str]]
) -> str:
    """Write a Meet transcript exported to Drive as a Drive source writes one: its text as
    exported, with a `marker` map of names alone; its address."""
    doc_id = uuid.uuid4().hex
    said = "".join(f"{who}: {words}\n\n" for who, words in lines)
    content = (
        f"## **{title}**\n\n# **Attendees**\n\n{', '.join(attendees)}\n\n# **Transcript**\n\n"
        f"### 00:05:00\n\n{said}### Meeting ended after 00:30:00 👋\n\n{_MEET_NOTICE}"
    )
    tm = drive_export_turn_map(content, item_time=START)
    assert tm is not None and tm.time_precision == "marker"
    uri = f"https://docs.google.com/document/d/{doc_id}"
    f = {"id": doc_id, "name": title, "modifiedTime": "2026-11-03T14:00:00Z"}
    meta = ItemMeta(doc_id, uri, "meeting_transcript", START, title)
    item = DiscussionItem(meta, title, content, tm, {})
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await discussion_writes.write_item(src, f, item, ingested_format="transcript")
    return uri


async def thread(
    src: KnowledgeSource,
    title: str,
    lines: Sequence[tuple[str, str]],
    participants: Sequence[Participant],
) -> str:
    """Write a Slack thread as a Slack source writes a chat item: one message a line,
    each placed on the participant of its name; its address."""
    uri = f"https://acme.slack.com/archives/C0LAUNCH/p{uuid.uuid4().int % 10**16:016d}"
    text, turns = "", []
    for n, (who, words) in enumerate(lines, 1):
        paragraph = f"{who}: {words}"
        turns.append(
            Turn(
                turn_id=n,
                speaker=who,
                speaker_ref=speaker_ref(who, participants),
                offset_start_ms=None,
                offset_end_ms=None,
                said_at=START + timedelta(minutes=n),
                char_start=len(text),
                char_end=len(text) + len(paragraph),
                permalink=f"{uri}?m={n}",
                asr_confidence=None,
            )
        )
        text += f"{paragraph}\n\n"
    tm = TurnMap(
        kind="chat",
        item_type="slack_thread",
        item_time=START,
        time_precision="turn",
        recording_start=None,
        recording_link="",
        topic="",
        participants=tuple(participants),
        turns=tuple(turns),
        low_confidence=(),
        confidence_available=False,
    )
    item_id = uri.rsplit("/p", 1)[-1]
    f = {"id": f"thread-{item_id}", "name": title, "modifiedTime": "2026-11-03T14:00:00Z"}
    meta = ItemMeta(f["id"], uri, "slack_thread", START, title)
    item = DiscussionItem(meta, title, text, tm, {"source_item_type": "slack_thread"})
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await discussion_writes.write_item(src, f, item, ingested_format="markdown")
    return uri


async def rendered_thread(
    src: KnowledgeSource,
    messages: Sequence[Mapping[str, Any]],
    people: Mapping[str, slack.Person],
    *,
    team: str,
    channel: str,
    channel_name: str,
) -> str:
    """Write the Slack thread `messages`, the first its parent, as the Slack sync renders
    and writes one, each turn with its author kind; its address."""
    ts = str(messages[0]["ts"])
    rendered = slack.render(
        messages,
        item_type="slack_thread",
        channel_id=channel,
        channel_name=channel_name,
        team_url="https://acme.slack.com/",
        thread_ts=ts,
        people=people,
    )
    assert rendered is not None
    uri = slack.thread_address(team, channel, ts)
    title = slack.thread_title(channel_name, rendered.first_at)
    f = {"id": f"{channel}/{ts}", "name": title, "modifiedTime": rendered.last_at.isoformat()}
    meta = slack.rendered_meta(
        rendered,
        item_id=f["id"],
        address=uri,
        title=title,
        channel_id=channel,
        channel_name=channel_name,
        thread_ts=ts,
    )
    metadata = {"source_item_type": "slack_thread", "source_channel_id": channel}
    item = DiscussionItem(meta, title, rendered.text, rendered.turn_map, metadata)
    with pipeline_actor(SYNC_WORKER_ACTOR):
        assert await discussion_writes.write_item(
            src, f, item, ingested_format="slack", description=f"Slack thread in #{channel_name}"
        )
    return uri


async def mined(
    org: str,
    namespace: str,
    doc_namespace: str,
    uri: str,
    *,
    scenario: str,
    speaker: str,
    words: str,
    turn_id: int,
) -> tuple[str, str]:
    """A decision the extractor holds in `namespace`, mined from the transcript `uri` of
    `doc_namespace` at revision 1, its outcome and one quote being `speaker`'s turn
    `turn_id`: (memory key, memory id)."""
    outcome = f"{speaker}: {words}"
    citation = f"knowledge:{doc_namespace}/{uri}#{scenario}"
    key = await _lineage.record_as_extractor(org, namespace, citation, scenario, outcome)
    quote = Quote(words, turn_id, speaker, None, None, None, "")
    await _lineage.record_mined(org, namespace, key, doc_namespace, uri, scenario, quote)
    return key, str((await _lineage.rows(org, namespace))[key]["memory_id"])
