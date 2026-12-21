"""A Slack thread or channel-day as a document and its turn map
(`server.knowledge.domain.slack.render`): a message's text, attachments and blocks, and
who wrote each turn; and the pure checks a sync turn runs on it: the stored message ts,
the quiet period, lost content and the listing key."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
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
        starter=kw.get("starter"),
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
    assert {p.store_kind for p in tm.participants} == {"slack"}
    assert [t.speaker_ref for t in tm.turns] == [0, 1]
    assert slack.message_text(out.text, tm.turns[1]) == "yes"


def test_a_thread_names_its_starter_and_a_channel_day_no_one() -> None:
    ts = slack.ts_of(AT)
    parent = _msg(AT, "ship it?", thread_ts=ts)
    reply = _msg(AT + timedelta(minutes=1), "yes", BEN, thread_ts=ts)
    assert _render([parent, reply], ts, starter=parent).author == "Ana Lima"
    # Retention cut the parent: its writer is still the thread's starter.
    assert _render([reply], ts, starter=parent).author == "Ana Lima"
    assert _render([_msg(AT, "standup")]).author == ""
    bot = {"type": "message", "ts": ts, "text": "build ok", "subtype": "bot_message"}
    started = {**bot, "bot_profile": {"name": "CI"}, "thread_ts": ts}
    assert _render([started], ts, starter=started).author == "CI"
    # A member the people lookup could not name, or did not look up: no name.
    zed = _msg(AT, "hi", "U0000ZED1", thread_ts=ts)
    assert (
        _render(
            [zed], ts, people={"U0000ZED1": Person("U0000ZED1", "U0000ZED1")}, starter=zed
        ).author
        == ""
    )
    assert _render([reply], ts, starter=zed).author == ""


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


MESSAGES: dict[str, dict[str, Any]] = json.loads(
    (Path(__file__).parent / "fixtures" / "native" / "slack" / "messages.json").read_text()
)
CY = "U0123ABCF"
CREW = {**PEOPLE, CY: Person(CY, "Cy Park")}
DAY_TITLE = "#design · messages of 3 Dec 2026"


def _said(*names: str, people: dict[str, Person] = CREW) -> slack.Rendered:
    """The fixture messages `names` rendered as one channel-day."""
    return _render([MESSAGES[n] for n in names], people=people)


def test_an_alert_with_no_text_renders_its_attachment_title_text_and_fields() -> None:
    out = _said("alert_attachment")
    assert out.text.endswith(
        "Monitor (14:04 UTC): Paging @Cy Park\n"
        "Disk usage high (https://status.example.com/alerts/42)\n"
        "Volume /data is at 91% & rising\n"
        "Host: db-1\n"
        "Ticket: abc-123-x\n"
        "Monitor"
    )
    assert "Disk usage high on db-1" not in out.text, "a fallback renders only alone"
    assert "[no text]" not in out.text and out.rich_messages == 1


def test_a_fallback_that_repeats_the_text_appears_once() -> None:
    text = _said("fallback_equals_text").text
    assert text.endswith("Builds (14:05 UTC): Build 512 passed\nCoverage 87%")
    assert "Coverage report" not in text


def test_blocks_under_an_empty_text_render_lists_quotes_and_code() -> None:
    out = _said("rich_text_lists")
    assert out.text.endswith(
        "Ana Lima (14:06 UTC): Release steps for @Ben Ode:\n"
        "• freeze the branch\n"
        "• tag the build\n"
        "  1. build\n"
        "  2. test\n"
        "\\> no deploys on Friday\n"
        "make build\n"
        "make test"
    )
    assert out.skipped_block_types == {"divider": 1} and out.rich_messages == 1


def test_code_keeps_its_indentation_and_repeated_lines_and_text_keeps_its_characters() -> None:
    text = _said("preformatted_code").text
    assert text.endswith(
        "Ana Lima (14:07 UTC): 部署完了 — café & crème\n"
        "Stage: <prod>\n"
        "    if x:\n"
        "        y = 'é'\n"
        "}\n"
        "}"
    )
    titles = [s.path[-1] for s in detect_sections(text) if s.path]
    assert titles == ["3 Dec 2026 UTC"]


def test_a_tab_indented_code_line_starts_no_section() -> None:
    code = {"type": "text", "text": "page = (\n\t<h1>Title</h1>\n\t```"}
    block = {
        "type": "rich_text",
        "elements": [{"type": "rich_text_preformatted", "elements": [code]}],
    }
    out = _render([_msg(AT, "", blocks=[block])])
    assert out.text.endswith("(14:02 UTC): page = (\n\t\\<h1>Title</h1>\n\t\\```")
    assert [s.path[-1] for s in detect_sections(out.text) if s.path] == ["3 Dec 2026 UTC"]


def test_a_client_message_and_a_link_preview_render_their_text_alone() -> None:
    out = _said("client_message", "link_preview")
    assert out.text.endswith(
        "Ana Lima (14:02 UTC): Ship the plan (https://docs.example.com/plan) today\n\n"
        "Ben Ode (14:03 UTC): see https://docs.example.com/page"
    )
    assert "Words the linked page shows" not in out.text
    assert out.rich_messages == 0 and out.skipped_block_types == {}


def test_a_message_past_the_bound_is_cut_with_a_line_that_says_so() -> None:
    lines = ["x" * 999] * 50
    out = _render([_msg(AT, "\n".join(lines))])
    said = slack.message_text(out.text, out.turn_map.turns[0])
    assert said.endswith("\n[message cut at 40,000 characters]")
    assert len(said) <= slack.MAX_MESSAGE_CHARS + len("\n[message cut at 40,000 characters]")
    one_line = _render([_msg(AT, "y" * 50_000)])
    assert slack.message_text(one_line.text, one_line.turn_map.turns[0]) == (
        "y" * (slack.MAX_MESSAGE_CHARS - 1) + "\n[message cut at 40,000 characters]"
    )


def test_members_named_by_blocks_and_attachments_are_looked_up() -> None:
    names = ("rich_text_lists", "alert_attachment", "client_message")
    assert slack.mentioned([MESSAGES[n] for n in names]) == {ANA, BEN, CY}
    # A block under a text is not rendered, so the member it names is not looked up.
    shadowed = {**MESSAGES["rich_text_lists"], "text": "steps"}
    assert slack.mentioned([shadowed]) == {ANA}
    # A fallback renders only when its attachment shows nothing else, and only then is
    # the member it alone names looked up.
    paging = {"fallback": f"<@{BEN}> paged", "color": "danger"}
    titled = _msg(AT, "", attachments=[{**paging, "title": "Disk usage high"}])
    assert slack.mentioned([titled]) == slack.listed_ids(titled) == {ANA}
    alone = _msg(AT, "", attachments=[paging])
    assert slack.mentioned([alone]) == slack.listed_ids(alone) == {ANA, BEN}
    # A button beside a section renders nothing, and a `plain_text` header prints its
    # text as it is: neither names a member to look up.
    button = {"type": "button", "text": {"type": "plain_text", "text": f"Ping <@{BEN}>"}}
    section = {"type": "section", "text": {"type": "mrkdwn", "text": "Deploy done"}}
    header = {"type": "header", "text": {"type": "plain_text", "text": f"Paged <@{CY}>"}}
    deploy = _msg(AT, "", blocks=[header, {**section, "accessory": button}])
    assert slack.mentioned([deploy]) == slack.listed_ids(deploy) == {ANA}
    out = _render([deploy], people=CREW)
    assert slack.message_text(out.text, out.turn_map.turns[0]) == f"Paged <@{CY}>\nDeploy done"


APP = "U0123APPS"


@pytest.mark.parametrize(
    ("message", "account"),
    [
        (MESSAGES["alert_attachment"], ("Monitor", True)),  # a bot id and the bot subtype
        ({**_msg(AT, "hook"), "user": "", "subtype": "bot_message"}, ("bot", True)),  # a webhook
        (_msg(AT, "deployed", APP), ("Deploys", True)),  # a member users.info calls a bot
        # A member's account posting through an app: the account stays a person's.
        ({**_msg(AT, "deployed"), "bot_id": "B0123DPLY"}, ("Ana Lima", False)),
    ],
)
def test_each_turn_of_a_machine_message_says_bot(
    message: dict[str, Any], account: tuple[str, bool]
) -> None:
    people = {**PEOPLE, APP: Person(APP, "Deploys", non_human=True)}
    out = _render([message, _msg(AT + timedelta(minutes=9), "thanks", BEN)], people=people)
    first, second = out.turn_map.turns
    assert (first.author_kind, second.author_kind) == ("bot", "person")
    who = out.turn_map.participants
    assert (who[first.speaker_ref].name, who[first.speaker_ref].non_human) == account
    assert (who[second.speaker_ref].name, who[second.speaker_ref].non_human) == ("Ben Ode", False)


BUTTON = {"type": "button", "text": "Rerun", "url": "https://ci.example.com/512"}
# An attachment that adds no line: its fallback repeats the text, its colour and button
# render nothing.
BAR = {"fallback": "Build 512 passed", "color": "good", "actions": [BUTTON]}
IMAGE = {"type": "image", "image_url": "https://img.example.com/chart.png", "alt_text": "chart"}


def _plain_day() -> list[dict[str, Any]]:
    """A day of messages whose attachments and blocks add no line to their text: a client
    message, a link preview, a shared file, a colour bar and blocks that render nothing."""
    files = {"subtype": "file_share", "files": [{"name": "plan.pdf"}]}
    shared = {**_msg(AT + timedelta(minutes=6), ""), **files}
    bar = _msg(AT + timedelta(minutes=7), "Build 512 passed", attachments=[BAR])
    shapes = _msg(AT + timedelta(minutes=8), "", blocks=[{"type": "divider"}, IMAGE])
    return [MESSAGES["client_message"], MESSAGES["link_preview"], shared, bar, shapes]


def test_attachments_and_blocks_that_add_no_line_render_and_count_nothing() -> None:
    out = _render(_plain_day())
    assert "Ben Ode (14:03 UTC): see https://docs.example.com/page\n\n" in out.text
    assert out.text.endswith(
        "Ana Lima (14:08 UTC): [file: plan.pdf]\n\n"
        "Ana Lima (14:09 UTC): Build 512 passed\n\n"
        "Ana Lima (14:10 UTC): [no text]"
    )
    assert out.rich_messages == 0 and out.skipped_block_types == {"divider": 1, "image": 1}


def test_a_line_that_repeats_the_text_once_names_are_read_is_not_counted() -> None:
    out = _render([_msg(AT, f"<@{BEN}>", attachments=[{"pretext": "@Ben Ode"}])])
    assert out.text.endswith("Ana Lima (14:02 UTC): @Ben Ode") and out.rich_messages == 0


def test_a_day_without_attachment_or_block_lines_keeps_its_listing_key() -> None:
    day = _plain_day()
    # The key these messages have with their attachments and blocks unread, so a day
    # stored with it is not rendered or written again.
    pinned = "6ac3c03c7ba0055f9a517b3af832b1d73e8a856e5011432396021785911052e1"
    assert slack.listing_sha256(DAY_TITLE, day) == pinned
    pressed = {**day[3], "attachments": [{**BAR, "color": "danger", "actions": []}]}
    assert slack.listing_sha256(DAY_TITLE, [*day[:3], pressed, day[4]]) == pinned
    with_alert = slack.listing_sha256(DAY_TITLE, [*day, MESSAGES["alert_attachment"]])
    plain_alert = {**MESSAGES["alert_attachment"], "attachments": []}
    assert with_alert != slack.listing_sha256(DAY_TITLE, [*day, plain_alert])
    edited = {**MESSAGES["alert_attachment"], "attachments": [{"text": "other"}]}
    assert with_alert != slack.listing_sha256(DAY_TITLE, [*day, edited])
    recoloured = {**edited, "attachments": [{"text": "other", "color": "warning"}]}
    assert slack.listing_sha256(DAY_TITLE, [*day, recoloured]) == (
        slack.listing_sha256(DAY_TITLE, [*day, edited])
    )
