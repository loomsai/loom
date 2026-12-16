"""A Slack thread or channel-day as a document and its turn map
(`server.knowledge.domain.slack.render`), and the pure checks a sync turn runs on it:
the stored message ts, the quiet period, lost content and the listing key."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.domain import slack
from server.knowledge.domain.section_split import detect_sections
from server.knowledge.domain.slack import Person

URL = "https://acme.slack.com/"
CID = "C0123ABCD"
AT = datetime(2026, 12, 3, 14, 2, tzinfo=UTC)
ANA, BEN = "U0123ABCD", "U0123ABCE"
PEOPLE = {ANA: Person(ANA, "Ana Lima", "ana@example.com"), BEN: Person(BEN, "Ben Ode")}


def _msg(at: datetime, text: str, user: str = ANA, **kw: Any) -> dict[str, Any]:
    return {"type": "message", "ts": slack.ts_of(at), "user": user, "text": text, **kw}


def _render(messages: list[dict[str, Any]], thread_ts: str = "", **kw: Any) -> slack.Rendered:
    item_type = "slack_thread" if thread_ts else "slack_channel_day"
    found = slack.render(
        messages,
        item_type=item_type,
        channel_id=CID,
        channel_name="design",
        team_url=URL,
        thread_ts=thread_ts,
        people=kw.get("people", PEOPLE),
    )
    assert found is not None
    return found


def test_a_thread_over_two_days_has_a_heading_per_utc_day_and_a_paragraph_per_message() -> None:
    ts = slack.ts_of(AT)
    later = AT + timedelta(hours=11)
    out = _render([_msg(AT, "ship it?", thread_ts=ts), _msg(later, "yes", BEN, thread_ts=ts)], ts)
    assert out.text == (
        "# 3 Dec 2026 UTC\n\nAna Lima (14:02 UTC): ship it?\n\n"
        "# 4 Dec 2026 UTC\n\nBen Ode (01:02 UTC): yes"
    )
    assert out.last_at == later and out.first_at == AT and out.message_count == 2
    tm = out.turn_map
    assert (tm.kind, tm.item_type, tm.time_precision, tm.topic) == (
        "chat",
        "slack_thread",
        "turn",
        "#design",
    )
    assert [t.turn_id for t in tm.turns] == [1, 2]
    for turn in tm.turns:
        assert out.text[turn.char_start : turn.char_end].startswith(turn.speaker)
    assert tm.turns[0].permalink == f"{URL}archives/{CID}/p{ts.replace('.', '')}"
    reply_ts = slack.ts_of(later)
    assert tm.turns[1].permalink.endswith(f"p{reply_ts.replace('.', '')}?thread_ts={ts}&cid={CID}")
    assert [(p.name, p.store_id) for p in tm.participants] == [("Ana Lima", ANA), ("Ben Ode", BEN)]
    assert [t.speaker_ref for t in tm.turns] == [0, 1]
    assert slack.message_text(out.text, tm.turns[1]) == "yes"


def test_titles_hold_no_message_text() -> None:
    assert slack.thread_title("design", AT) == "#design · thread started 14:02 UTC · 3 Dec 2026"
    assert slack.day_title("design", AT.date()) == "#design · messages of 3 Dec 2026"


def test_mentions_links_and_entities_read_as_words() -> None:
    text = "<@U0123ABCE> see <#C0999ZZZZ|eng> and <https://x.y|spec> &lt;b&gt;"
    out = _render([_msg(AT, text)])
    assert "@Ben Ode see #eng and spec (https://x.y) <b>" in out.text
    escaped = _render([_msg(AT, "first\n&lt;h1&gt;x")])
    assert "\n\\<h1>x" in escaped.text


def test_files_bots_and_webhooks_are_labelled() -> None:
    files = [{"name": "plan.pdf"}]
    out = _render(
        [
            _msg(AT, "", subtype="file_share", files=files),
            {
                "type": "message",
                "ts": slack.ts_of(AT + timedelta(minutes=1)),
                "text": "build ok",
                "subtype": "bot_message",
                "bot_id": "B0123",
                "bot_profile": {"name": "CI"},
            },
            {
                "type": "message",
                "ts": slack.ts_of(AT + timedelta(minutes=2)),
                "text": "hook",
                "subtype": "bot_message",
            },
        ]
    )
    assert "Ana Lima (14:02 UTC): [file: plan.pdf]" in out.text
    assert "CI (14:03 UTC): build ok" in out.text and "bot (14:04 UTC): hook" in out.text


@pytest.mark.parametrize(
    "extra",
    [
        {"subtype": "channel_join"},
        {"subtype": "channel_topic"},
        {"subtype": "tombstone"},
        {"user": "USLACKBOT"},
        {"subtype": "something_new"},
    ],
)
def test_system_messages_are_left_out(extra: dict[str, Any]) -> None:
    kept = _msg(AT, "kept")
    out = _render([kept, {**_msg(AT + timedelta(minutes=1), "left out"), **extra}])
    assert "left out" not in out.text and out.message_count == 1


def test_message_text_that_would_start_a_section_is_neutralised() -> None:
    lines = ["# x", "```", "<h1>x</h1>", "---"]
    people = {ANA: Person(ANA, "# boss")}
    out = _render([_msg(AT, line) for line in lines], people=people)
    titles = [s.path[-1] for s in detect_sections(out.text) if s.path]
    assert titles == ["3 Dec 2026 UTC"]


def test_without_names_the_labels_are_member_ids() -> None:
    out = _render([_msg(AT, "hi")], people={})
    assert out.text.endswith(f"{ANA} (14:02 UTC): hi")
    assert [(p.name, p.email) for p in out.turn_map.participants] == [(ANA, "")]


def test_speaker_keys_hold_the_slack_id_email_and_name() -> None:
    keys = _render([_msg(AT, "hi")]).turn_map.speaker_keys()
    assert {"slack_id:u0123abcd", "email:ana@example.com", "name:ana lima"} <= set(keys)


def test_stored_ts_reads_each_turn_s_permalink_exactly() -> None:
    ts = slack.ts_of(AT)
    reply = slack.ts_of(AT + timedelta(seconds=1, microseconds=100))
    out = _render([_msg(AT, "a", thread_ts=ts), _msg(AT.replace(second=1), "b", thread_ts=ts)], ts)
    assert slack.stored_ts(out.turn_map) == frozenset(out.message_ts)
    assert reply not in out.message_ts
    broken = out.turn_map.turns[0].__class__(
        **{
            **{f: getattr(out.turn_map.turns[0], f) for f in out.turn_map.turns[0].__slots__},
            "permalink": "https://acme.slack.com/archives/C0123ABCD/oops",
        }
    )
    from dataclasses import replace

    assert slack.stored_ts(replace(out.turn_map, turns=(broken,))) is None


def test_a_document_is_quiet_six_hours_after_its_last_message() -> None:
    now = AT + timedelta(hours=6)
    assert not slack.quiet_enough("2026-12-03T14:03:00.000Z", now)
    assert slack.quiet_enough("2026-12-03T14:02:00.000Z", now)
    assert slack.quiet_enough("not a stamp", now)


def _lost(prior: slack.Rendered, now: list[dict[str, Any]]) -> bool:
    message_ts, newest_edit = slack.shape(now)
    return slack.lost_content(
        prior_count=prior.message_count,
        prior_last_ts=prior.message_ts[-1],
        prior_read_at=(AT + timedelta(hours=1)).isoformat(),
        message_ts=message_ts,
        newest_edit=newest_edit,
    )


def test_lost_content_is_false_only_for_an_append() -> None:
    a, b = _msg(AT, "a"), _msg(AT + timedelta(minutes=1), "b")
    prior = _render([a, b])
    assert not _lost(prior, [a, b, _msg(AT + timedelta(minutes=2), "c")])
    assert _lost(prior, [a])
    edited = {**b, "text": "b2", "edited": {"ts": slack.ts_of(AT + timedelta(hours=2))}}
    assert _lost(prior, [a, edited])
    assert slack.shape([a, b])[0] == prior.message_ts
    assert not slack.lost_content(
        prior_count=2,
        prior_last_ts=prior.message_ts[-1],
        prior_read_at=(AT + timedelta(hours=1)).isoformat(),
        message_ts=(a["ts"],),
        newest_edit=None,
        moved=(b["ts"],),
    )


def test_the_listing_key_changes_with_what_is_written_and_nothing_else() -> None:
    a, b = _msg(AT, "a"), _msg(AT + timedelta(minutes=1), "b")
    key = slack.listing_sha256("t", [a, b])
    assert key == slack.listing_sha256("t", [b, a])
    assert key != slack.listing_sha256("t", [a, {**b, "text": "c"}])
    assert key != slack.listing_sha256("u", [a, b])
    assert key != slack.listing_sha256("t", [a])
    assert key != slack.listing_sha256("t", [a, {**b, "files": [{"name": "x.pdf"}]}])
    same = {**b, "edited": {"ts": b["ts"]}, "reactions": [{"name": "+1"}]}
    assert key == slack.listing_sha256("t", [a, same])


def test_the_rules_view_of_a_day_is_the_item_as_a_whole() -> None:
    out = _render([_msg(AT, "hi")])
    meta = slack.rendered_meta(
        out,
        item_id="i",
        address="a",
        title="t",
        channel_id=CID,
        channel_name="design",
        thread_ts="",
    )
    assert meta == slack.day_meta(
        item_id="i",
        address="a",
        title="t",
        channel_id=CID,
        channel_name="design",
        item_time=out.last_at,
    )
    thread = slack.rendered_meta(
        out,
        item_id="i",
        address="a",
        title="t",
        channel_id=CID,
        channel_name="design",
        thread_ts=out.message_ts[0],
    )
    assert not thread.item_rules_only and thread.participant_slack_ids == (ANA,)
    assert thread.participant_emails == ("ana@example.com",)
