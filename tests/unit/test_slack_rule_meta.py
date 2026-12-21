"""What the gate and the stored sweep judge a Slack item by
(`server.knowledge.domain.slack`): a listed thread's meta, a channel-day's messages one
by one, a stored thread or day from its turn map, the opt-out reaction's name and the
token scopes a participant rule needs."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.domain import slack
from server.knowledge.domain.slack import Person
from server.knowledge.domain.source_rules import Rule, RuleSet, parse_rule

URL = "https://acme.slack.com/"
TEAM, CID = "T0123ABCD", "C0123ABCD"
AT = datetime(2026, 12, 3, 14, 2, tzinfo=UTC)
ANA, BEN, CAROL = "U0123ABCD", "U0123ABCE", "U0123ABCF"
PEOPLE = {
    ANA: Person(ANA, "Ana Lima", "ana@example.com"),
    BEN: Person(BEN, "Ben Ode"),
    CAROL: Person(CAROL, "Carol"),
}


def _msg(at: datetime, text: str, user: str = ANA, **kw: Any) -> dict[str, Any]:
    return {"type": "message", "ts": slack.ts_of(at), "user": user, "text": text, **kw}


def _rule(kind: str, value: dict[str, str]) -> Rule:
    rule_kind, v, keys = parse_rule("slack", kind, value, "")
    return Rule("r_1", rule_kind, v, keys, "", "", AT)


@pytest.mark.parametrize(
    ("raw", "name", "valid"),
    [
        (" :No_Entry_Sign: ", "no_entry_sign", True),
        ("+1", "+1", True),
        ("man's_shoe", "man's_shoe", True),
        ("no entry", "no entry", False),
        (":", "", False),
        (None, "", False),
    ],
)
def test_an_opt_out_name_is_stored_bare_and_lower_case(
    raw: str | None, name: str, valid: bool
) -> None:
    assert slack.optout_name(raw) == name
    assert slack.valid_optout(name) is valid


def test_reactions_are_read_by_their_base_name() -> None:
    m = {"reactions": [{"name": "thumbsup::skin-tone-2"}, {"name": "no_entry_sign"}, {}, "x"]}
    assert slack.reaction_names(m) == ("thumbsup", "no_entry_sign")
    assert slack.reaction_names({}) == ()


def test_each_participant_rule_names_the_scopes_it_needs_in_one_order() -> None:
    email = _rule("participant", {"email": "ana@example.com"})
    name = _rule("participant", {"speaker_name": "Ana"})
    sid = _rule("participant", {"slack_user_id": ANA})
    title = _rule("title_contains", {"text": "salary"})
    assert slack.rule_scopes([email]) == ("users:read", "users:read.email")
    assert slack.rule_scopes([name, email]) == ("users:read", "users:read.email")
    assert slack.rule_scopes([name]) == ("users:read",)
    assert slack.rule_scopes([sid, title]) == ()


def _parent(**kw: Any) -> dict[str, Any]:
    ts = slack.ts_of(AT)
    return _msg(
        AT,
        "hi <@U0123ABCF>, the plan",
        thread_ts=ts,
        reply_count=2,
        latest_reply=slack.ts_of(AT + timedelta(days=2)),
        reply_users=[BEN],
        **kw,
    )


def _listing(parent: dict[str, Any], people: dict[str, Person] | None = None) -> Any:
    ts = parent["ts"]
    return slack.listing_meta(
        parent,
        item_id=f"{CID}/{ts}",
        address=slack.thread_address(TEAM, CID, ts),
        title="#design · thread",
        channel_id=CID,
        channel_name="design",
        people=PEOPLE if people is None else people,
    )


def test_a_listed_thread_is_judged_by_its_newest_reply_its_first_line_and_its_people() -> None:
    parent = _parent(reply_users_count=1, reactions=[{"name": "eyes"}])
    meta = _listing(parent)
    assert meta.item_time == AT + timedelta(days=2) and meta.starts_at == AT
    assert meta.first_line == "hi @Carol, the plan"
    assert meta.participant_slack_ids == (ANA, BEN)
    assert meta.participant_emails == ("ana@example.com",)
    assert meta.participants_known and meta.reactions == ("eyes",)
    assert (meta.channel_id, meta.thread_ts, meta.topic) == (CID, parent["ts"], "#design")
    assert slack.listed_ids(parent) == {ANA, BEN, CAROL}


def test_a_parent_with_no_text_is_judged_by_its_attachment_and_names_its_members() -> None:
    """Fails when the listing looks up only the members the text names: an alert's line
    would then show a member id where the stored copy shows the name, and a title rule
    on the name would pass the listing and remove the stored copy later."""
    alert = {"pretext": "Paging <@U0123ABCF>", "title": "Disk usage high", "color": "danger"}
    parent = {**_parent(reply_users_count=1, attachments=[alert]), "text": ""}
    assert slack.listed_ids(parent) == {ANA, BEN, CAROL}
    assert _listing(parent).first_line == "Paging @Carol"
    named = {"type": "rich_text_section", "elements": [{"type": "user", "user_id": CAROL}]}
    blocks = [{"type": "rich_text", "elements": [named]}]
    assert slack.listed_ids({**_parent(blocks=blocks), "text": ""}) == {ANA, BEN, CAROL}


def test_a_listed_thread_names_who_started_it_and_whether_a_bot_did() -> None:
    person = _listing(_parent())
    assert (person.author_id, person.author_non_human) == (ANA, False)
    bot = _parent(bot_id="B0000BOT1", subtype="bot_message", bot_profile={"name": "Deploys"})
    del bot["user"]
    meta = _listing(bot)
    assert (meta.author_id, meta.author_non_human) == ("B0000BOT1", True)
    excluded = RuleSet((_rule("author", {"non_human": "true"}),), kind="slack").excludes(meta)
    assert excluded == "r_1"
    unknown = _listing(_parent(user="U0000NEW1"), people={})
    assert (unknown.author_id, unknown.author_non_human) == ("U0000NEW1", False)


def test_an_app_s_message_names_its_member_whether_or_not_a_name_was_looked_up() -> None:
    """Fails when an app's message (a member id and a bot id) is written by its bot id on
    a listing or a day's message read with no name lookup, and by its member id once the
    name is known, as the render and the stored copy name it: an author rule would keep
    an unchanged listing out and leave its stored copy, or miss it."""
    app, bot = "U0123ABCG", "B0000BOT1"
    ts = slack.ts_of(AT)
    parent = _parent(user=app, bot_id=bot, bot_profile={"name": "Deploys"})
    reply = _msg(AT + timedelta(hours=1), "yes", BEN, thread_ts=ts)
    named = {**PEOPLE, app: Person(app, "Deploys", non_human=True)}
    metas = [
        meta
        for people in ({}, named)
        for meta in (
            _listing(parent, people=people),
            slack.message_meta(
                parent,
                channel_id=CID,
                channel_name="design",
                team_id=TEAM,
                people=people,
                item_time=AT,
            ),
        )
    ]

    def render(kept: list[dict[str, Any]], people: dict[str, Person]) -> slack.Rendered:
        found = slack.render(
            kept,
            item_type="slack_thread",
            channel_id=CID,
            channel_name="design",
            team_url=URL,
            thread_ts=ts,
            people=people,
            starter=parent,
        )
        assert found is not None
        return found

    cut = render([reply], PEOPLE)  # the parent cut: its writer's name never looked up
    whole = render([parent, reply], named)
    assert cut.author_id == whole.author_id == app
    stored = slack.stored_item_meta(
        uri=slack.thread_address(TEAM, CID, ts),
        title="t",
        metadata={
            "source_item_type": "slack_thread",
            "source_channel_id": CID,
            "source_thread_ts": ts,
        },
        content=whole.text,
        turn_map=whole.turn_map,
    )
    by_member, by_bot = (
        RuleSet((_rule("author", {"author_id": who}),), kind="slack") for who in (app, bot)
    )
    for meta in (*metas, stored):
        assert (meta.author_id, meta.author_non_human) == (app, True), meta.item_id
        assert (by_member.excludes(meta), by_bot.excludes(meta)) == ("r_1", None)


def test_a_title_rule_reads_the_first_200_characters_of_the_first_message() -> None:
    parent = _parent(reply_users_count=1)
    head = "plan " + "x" * 195
    parent["text"] = head + " salary"
    meta = _listing(parent)
    assert meta.first_line == head

    def excluded(words: str) -> bool:
        rules = RuleSet((_rule("title_contains", {"text": words}),), kind="slack")
        return rules.excludes(meta) is not None

    assert excluded("plan") and not excluded("salary")


@pytest.mark.parametrize(
    ("over", "known"),
    [({"reply_users_count": 2}, False), ({}, False), ({"reply_users_count": "1"}, False)],
)
def test_a_listing_that_may_leave_out_a_replier_is_not_a_full_list(
    over: dict[str, Any], known: bool
) -> None:
    assert _listing(_parent(**over)).participants_known is known


def test_all_authors_complete_a_listing_once_the_replies_are_read() -> None:
    parent = _parent(reply_users_count=2)
    replies = [parent, _msg(AT + timedelta(minutes=1), "ok", BEN), _msg(AT, "me too", CAROL)]
    meta = slack.with_authors(_listing(parent), replies, PEOPLE)
    assert meta.participants_known and set(meta.participant_slack_ids) == {ANA, BEN, CAROL}


def test_one_message_of_a_day_is_a_thread_of_its_own_with_the_day_s_time() -> None:
    m = _msg(AT, "lunch?", BEN, reactions=[{"name": "no_entry_sign"}])
    day_end = AT + timedelta(hours=5)
    meta = slack.message_meta(
        m, channel_id=CID, channel_name="design", team_id=TEAM, people=PEOPLE, item_time=day_end
    )
    assert meta.item_time == day_end and meta.thread_ts == m["ts"]
    assert meta.address == slack.thread_address(TEAM, CID, m["ts"])
    assert (meta.participant_slack_ids, meta.participant_names) == ((BEN,), ("Ben Ode",))
    assert meta.reactions == ("no_entry_sign",) and meta.first_line == "lunch?"


def _thread_rendered(messages: list[dict[str, Any]] | None = None) -> slack.Rendered:
    """A thread as the turn renders it, its parent the starter; `messages` the ones
    retention's cut kept, else all of them."""
    ts = slack.ts_of(AT)
    thread = [_msg(AT, "ship it?\nsoon", thread_ts=ts), _msg(AT + timedelta(hours=1), "yes", BEN)]
    found = slack.render(
        thread if messages is None else messages,
        item_type="slack_thread",
        channel_id=CID,
        channel_name="design",
        team_url=URL,
        thread_ts=ts,
        people=PEOPLE,
        starter=thread[0],
    )
    assert found is not None
    return found


def test_a_stored_thread_is_judged_as_the_turn_judged_its_write() -> None:
    rendered = _thread_rendered()
    ts = slack.ts_of(AT)
    uri = slack.thread_address(TEAM, CID, ts)
    metadata = {
        "ingested_from": f"{CID}/{ts}",
        "source_item_type": "slack_thread",
        "source_channel_id": CID,
        "source_channel_name": "design",
        "source_thread_ts": ts,
    }
    hook = {"uri": uri, "title": "t", "metadata": metadata, "content": rendered.text}
    stored = slack.stored_item_meta(**hook, turn_map=rendered.turn_map)
    written = slack.rendered_meta(
        rendered,
        item_id=f"{CID}/{ts}",
        address=uri,
        title="t",
        channel_id=CID,
        channel_name="design",
        thread_ts=ts,
    )
    for field in (
        "item_id",
        "address",
        "item_type",
        "topic",
        "first_line",
        "participant_emails",
        "participant_slack_ids",
        "participant_names",
        "participants_known",
        "starts_at",
        "channel_id",
        "thread_ts",
        "author_id",
        "author_non_human",
    ):
        assert getattr(stored, field) == getattr(written, field), field
    assert stored.first_line == "ship it?"
    assert (stored.author_id, stored.author_non_human) == (ANA, False)
    assert (_listing(_parent()).author_id, _listing(_parent()).author_non_human) == (ANA, False)
    blind = slack.stored_item_meta(**hook, turn_map=None)
    assert not blind.participants_known and blind.first_line == ""


def test_a_thread_whose_parent_the_cut_left_out_is_judged_by_its_starter_alone() -> None:
    """Fails when an author rule reads a reply's writer as the thread's starter: the
    written item names the parent's writer, whom the cut left out of the text, and the
    stored copy, whose first turn is a reply, names no starter (`no_author`)."""
    ts = slack.ts_of(AT)
    reply = _msg(AT + timedelta(hours=1), "deployed", "", thread_ts=ts, bot_id="B0000BOT1") | {
        "bot_profile": {"name": "Deploys"}
    }
    rendered = _thread_rendered([reply])
    uri = slack.thread_address(TEAM, CID, ts)
    written = slack.rendered_meta(
        rendered,
        item_id=f"{CID}/{ts}",
        address=uri,
        title="t",
        channel_id=CID,
        channel_name="design",
        thread_ts=ts,
    )
    assert (written.author_id, written.author_non_human) == (ANA, False)
    metadata = {
        "source_item_type": "slack_thread",
        "source_channel_id": CID,
        "source_thread_ts": ts,
    }
    hook = {"uri": uri, "title": "t", "metadata": metadata, "content": rendered.text}
    stored = slack.stored_item_meta(**hook, turn_map=rendered.turn_map)
    assert (stored.author_id, stored.author_non_human) == (None, None)
    bots = RuleSet((_rule("author", {"non_human": "true"}),), kind="slack")
    assert bots.excludes(written) is None and bots.excludes(stored) is None
    assert bots.why_unchecked(bots.rules[0], stored) == "no_author"
    ana = RuleSet((_rule("author", {"author_id": ANA}),), kind="slack")
    assert ana.excludes(written) == "r_1"


def _day() -> tuple[slack.Rendered, list[dict[str, Any]]]:
    messages = [
        _msg(AT, "standup"),
        _msg(AT + timedelta(minutes=1), "late", BEN),
        _msg(AT + timedelta(minutes=2), "same", ANA),
    ]
    found = slack.render(
        messages,
        item_type="slack_channel_day",
        channel_id=CID,
        channel_name="design",
        team_url=URL,
        thread_ts="",
        people=PEOPLE,
    )
    assert found is not None
    return found, messages


def test_a_stored_day_is_judged_per_message_as_the_turn_drops_them() -> None:
    rendered, messages = _day()
    uri = slack.day_address(TEAM, CID, AT.date())
    metadata = {
        "source_item_type": "slack_channel_day",
        "source_team_id": TEAM,
        "source_channel_id": CID,
        "source_channel_name": "design",
        "source_modified_at": (AT + timedelta(minutes=2)).isoformat(),
    }
    hook = {"uri": uri, "title": "d", "metadata": metadata, "content": rendered.text}
    parts = slack.stored_part_metas(**hook, turn_map=rendered.turn_map)
    day = slack.stored_item_meta(**hook, turn_map=rendered.turn_map)
    assert day.item_rules_only and day.item_type == "slack_channel_day"
    assert len(parts) == 3
    for part, m in zip(parts, messages, strict=True):
        turn = slack.message_meta(
            m,
            channel_id=CID,
            channel_name="design",
            team_id=TEAM,
            people=PEOPLE,
            item_time=part.item_time,
        )
        for field in (
            "item_id",
            "address",
            "thread_ts",
            "first_line",
            "participant_slack_ids",
            "participant_names",
            "participant_emails",
            "author_id",
            "author_non_human",
        ):
            assert getattr(part, field) == getattr(turn, field), field
    cut = slack.stored_part_metas(
        **{**hook, "content": rendered.text[:5]}, turn_map=rendered.turn_map
    )
    assert cut[-1].first_line == ""
    assert slack.stored_part_metas(**hook, turn_map=None) == ()
    thread = {**metadata, "source_item_type": "slack_thread"}
    assert slack.stored_part_metas(**{**hook, "metadata": thread}, turn_map=rendered.turn_map) == ()
