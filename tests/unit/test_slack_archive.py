"""A workspace export's members, lists, days, threads and per-message plan
(`server/knowledge/domain/slack_archive.py`), over exports `build_export` writes from a
`FakeSlack`, and the import figures' JSON round trip."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest

from server.knowledge.domain.slack import ts_of
from server.knowledge.domain.slack_archive import (
    CONVERSATION_LISTS,
    ArchiveChannel,
    ArchiveCounts,
    ArchiveFormatError,
    ArchiveUser,
    ThreadSpan,
    archive_team,
    day_in_window,
    layout,
    parse_channels,
    parse_day,
    parse_users,
    plan_members,
    plan_message,
    thread_index,
)
from tests.unit.slack_archive_fake import CONVERSATION_DAY, CONVERSATION_FOLDERS, build_export
from tests.unit.slack_fake import TEAM, FakeSlack

DESIGN, RANDOM, QUIET = "C0123ABCD", "C0123ABCF", "C0123ABCG"
ANA, BEN = "U0000ANA1", "U0000BEN1"
DAY1, DAY2, DAY3 = date(2026, 3, 1), date(2026, 3, 2), date(2026, 3, 3)
FLOOR = datetime(2026, 3, 10, 12, tzinfo=UTC)


def _at(day: date, hour: int, minute: int = 0) -> datetime:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=UTC)


def _msg(at: datetime, text: str = "hello", user: str = ANA, **kw: Any) -> dict[str, Any]:
    return {"type": "message", "ts": ts_of(at), "user": user, "text": text, **kw}


def _fake() -> FakeSlack:
    """`design` holds a day-1 message and a thread rooted on day 1 with replies on days 1
    and 3; `random` one day-2 message; `quiet` nothing."""
    fake = FakeSlack()
    fake.channel(DESIGN, "design")
    fake.channel(RANDOM, "random")
    fake.channel(QUIET, "quiet")
    fake.users[ANA] = {"id": ANA, "real_name": "Ana Lima", "profile": {"display_name": "ana"}}
    root_ts = ts_of(_at(DAY1, 10))
    root = _msg(_at(DAY1, 10), "the plan", thread_ts=root_ts, reply_count=2)
    fake.messages[DESIGN] = [_msg(_at(DAY1, 9)), root]
    fake.threads[(DESIGN, root_ts)] = [
        root,
        _msg(_at(DAY1, 11), "same day", BEN, thread_ts=root_ts),
        _msg(_at(DAY3, 8), "later", BEN, thread_ts=root_ts),
    ]
    fake.messages[RANDOM] = [_msg(_at(DAY2, 9), user=BEN)]
    return fake


def _names(data: bytes) -> list[str]:
    """The export's members, without its folders."""
    return [n for n in zipfile.ZipFile(io.BytesIO(data)).namelist() if not n.endswith("/")]


def _member(data: bytes, name: str) -> bytes:
    return zipfile.ZipFile(io.BytesIO(data)).read(name)


@pytest.mark.parametrize("wrap", ["", "export/"])
def test_plan_members_finds_the_lists_and_each_folders_days_in_order(wrap: str) -> None:
    data = build_export(_fake(), wrap=wrap)
    plan = plan_members([*_names(data), f"{wrap}notes.txt"])

    assert plan.prefix == wrap
    assert plan.channels_json == f"{wrap}channels.json"
    assert plan.users_json == f"{wrap}users.json"
    assert plan.conversation_lists == tuple(sorted(wrap + n for n in CONVERSATION_LISTS))
    assert plan.ignored == 1
    assert plan.days["design"] == (
        (DAY1, f"{wrap}design/{DAY1}.json"),
        (DAY3, f"{wrap}design/{DAY3}.json"),
    )
    assert plan.days["random"] == ((DAY2, f"{wrap}random/{DAY2}.json"),)
    assert "quiet" not in plan.days
    for folder in CONVERSATION_FOLDERS:
        assert plan.days[folder] == ((CONVERSATION_DAY, f"{wrap}{folder}/{CONVERSATION_DAY}.json"),)


def test_plan_members_sorts_days_whatever_the_member_order() -> None:
    plan = plan_members([f"design/{DAY3}.json", "channels.json", f"design/{DAY1}.json"])

    assert plan.days["design"] == ((DAY1, f"design/{DAY1}.json"), (DAY3, f"design/{DAY3}.json"))


@pytest.mark.parametrize(
    "names",
    [
        [],
        ["users.json"],
        ["a/channels.json", "b/channels.json"],
        ["a/b/channels.json"],
    ],
    ids=["empty", "no_channels_list", "two_folders", "nested_folder"],
)
def test_a_channels_list_not_at_the_root_or_in_one_folder_is_missing(names: list[str]) -> None:
    plan = plan_members(names)

    assert plan.channels_json is None
    assert plan.prefix == ""


def test_a_member_outside_the_day_file_shape_is_ignored() -> None:
    names = [
        "channels.json",
        "design/2026-02-30.json",
        f"design/{DAY1}.txt",
        f"design/sub/{DAY1}.json",
        "integration_logs.json",
        f"other/design/{DAY1}.json",
    ]

    plan = plan_members(names)

    assert plan.ignored == 5
    assert plan.days == {}


def test_a_wrapped_export_ignores_members_outside_its_folder() -> None:
    plan = plan_members(["export/channels.json", "users.json", f"design/{DAY1}.json"])

    assert plan.prefix == "export/"
    assert plan.users_json is None
    assert plan.ignored == 2


def test_layout_counts_the_conversation_folders_and_names_no_channel_for_them() -> None:
    data = build_export(_fake())
    plan = plan_members(_names(data))
    channels = parse_channels(_member(data, "channels.json"))

    lay = layout(plan, channels)

    assert [c.channel_id for c in lay.channels] == [DESIGN, RANDOM, QUIET]
    assert {c.folder for c in lay.channels}.isdisjoint(CONVERSATION_FOLDERS)
    assert lay.conversations_skipped == len(CONVERSATION_FOLDERS)
    assert [d for d, _ in lay.days[DESIGN]] == [DAY1, DAY3]
    assert lay.days[QUIET] == ()


def test_layout_without_conversations_skips_none() -> None:
    data = build_export(_fake(), dms=False)

    lay = layout(plan_members(_names(data)), parse_channels(_member(data, "channels.json")))

    assert lay.conversations_skipped == 0


def test_layout_sorts_channels_by_id() -> None:
    channels = [ArchiveChannel("C0000000B", "b", "b"), ArchiveChannel("C0000000A", "a", "a")]

    lay = layout(plan_members(["channels.json"]), channels)

    assert [c.channel_id for c in lay.channels] == ["C0000000A", "C0000000B"]


def test_parse_channels_keeps_valid_entries_and_the_first_of_a_repeat() -> None:
    raw = json.dumps(
        [
            {"id": DESIGN, "name": "design"},
            {"id": "lowercase", "name": "bad-id"},
            {"id": RANDOM, "name": ""},
            {"id": RANDOM, "name": "x" * 81},
            {"id": RANDOM, "name": 7},
            {"id": RANDOM, "name": "a/b"},
            "not an object",
            {"id": DESIGN, "name": "again"},
            {"id": QUIET, "name": "design"},
            {"id": RANDOM, "name": "random"},
        ]
    ).encode()

    assert parse_channels(raw) == [
        ArchiveChannel(DESIGN, "design", "design"),
        ArchiveChannel(RANDOM, "random", "random"),
    ]


@pytest.mark.parametrize("raw", [b'{"id": "C0123ABCD"}', b"[", b"\xff\xfe\x00", b"[" * 100_000])
def test_parse_channels_refuses_anything_but_a_list(raw: bytes) -> None:
    with pytest.raises(ArchiveFormatError) as e:
        parse_channels(raw)

    assert e.value.reason == "channels_not_a_list"
    assert str(e.value) == "channels_not_a_list"


def test_parse_users_reads_no_email_from_any_profile() -> None:
    fake = _fake()
    fake.users[BEN] = {
        "id": BEN,
        "real_name": "Ben Ode",
        "profile": {"email": "sentinel@example.com"},
    }
    data = build_export(fake)
    assert b"sentinel@example.com" in _member(data, "users.json")

    users = parse_users(_member(data, "users.json"))

    assert "sentinel@example.com" not in repr(users)
    assert "@" not in repr(users)
    assert users[BEN] == ArchiveUser(BEN, "u0000ben1", "Ben Ode", TEAM, is_bot=False)
    assert users[ANA].display_name == "ana"


def test_parse_users_names_and_workspace_fall_back_in_order() -> None:
    raw = json.dumps(
        [
            {
                "id": "U0000000A",
                "name": "a",
                "profile": {"real_name": "Profile Name", "team": "T0PROFILE"},
            },
            {"id": "U0000000B", "name": "b", "real_name": "Top Name", "team_id": "T0TOP0000"},
            {"id": "U0000000C", "name": "c", "profile": "not an object"},
            {"id": "U0000000D", "is_bot": True, "team_id": TEAM},
            {"id": "USLACKBOT", "name": "bot", "is_bot": False, "team_id": TEAM},
            {"id": "bad", "name": "x"},
            {"id": "U0000000A", "name": "repeat"},
            ["not an object"],
        ]
    ).encode()

    users = parse_users(raw)

    assert users == {
        "U0000000A": ArchiveUser("U0000000A", "a", "Profile Name", "T0PROFILE", is_bot=False),
        "U0000000B": ArchiveUser("U0000000B", "b", "Top Name", "T0TOP0000", is_bot=False),
        "U0000000C": ArchiveUser("U0000000C", "c", "c", "", is_bot=False),
        "U0000000D": ArchiveUser("U0000000D", "", "", TEAM, is_bot=True),
        "USLACKBOT": ArchiveUser("USLACKBOT", "bot", "bot", TEAM, is_bot=True),
    }


def test_parse_users_refuses_anything_but_a_list() -> None:
    with pytest.raises(ArchiveFormatError) as e:
        parse_users(b'{"members": []}')

    assert e.value.reason == "users_not_a_list"


def _user(uid: str, team: str, *, bot: bool = False) -> ArchiveUser:
    return ArchiveUser(uid, uid.lower(), uid.lower(), team, is_bot=bot)


@pytest.mark.parametrize(
    ("teams", "expected"),
    [
        ([("T0AAAAAAA", False), ("T0AAAAAAA", False), ("T0BBBBBBB", False)], "T0AAAAAAA"),
        ([("T0AAAAAAA", False), ("T0BBBBBBB", False)], ""),
        ([("T0AAAAAAA", False), ("T0BBBBBBB", True), ("T0BBBBBBB", True)], "T0AAAAAAA"),
        ([("", False), ("", False)], ""),
        ([], ""),
    ],
    ids=["majority", "tie", "bots_ignored", "no_team", "no_users"],
)
def test_archive_team_is_the_one_team_most_people_name(
    teams: list[tuple[str, bool]], expected: str
) -> None:
    users = {f"U{i:08d}": _user(f"U{i:08d}", t, bot=b) for i, (t, b) in enumerate(teams)}

    assert archive_team(users) == expected


def test_archive_team_of_a_built_export_is_its_workspace() -> None:
    data = build_export(_fake(), team="T0OTHER00")

    assert archive_team(parse_users(_member(data, "users.json"))) == "T0OTHER00"


def test_parse_day_keeps_only_the_fields_the_renderer_reads() -> None:
    raw = json.dumps(
        [
            {
                **_msg(_at(DAY1, 9), "  <b>as written</b> "),
                "client_msg_id": "x",
                "user_profile": {"real_name": "Ana Lima"},
                "blocks": [{"type": "rich_text"}],
                "replies": [{"user": BEN, "ts": "1"}],
                "files": [{"name": "plan.pdf", "title": "Plan", "url_private": "https://x"}, "no"],
                "bot_profile": {"name": "helper", "app_id": "A1", "id": "B1", "icons": {}},
                "edited": {"user": ANA, "ts": "1772355600.000000", "extra": 1},
                "reactions": [{"name": "eyes", "users": [BEN], "count": 1, "url": "x"}],
            },
            {"type": "message", "text": "no ts"},
            {"type": "message", "ts": "not-a-ts", "text": "bad ts"},
            "not an object",
            {**_msg(_at(DAY1, 10)), "files": "not a list", "edited": "not an object"},
        ]
    ).encode()

    first, second = parse_day(raw)

    assert first == {
        "type": "message",
        "ts": ts_of(_at(DAY1, 9)),
        "user": ANA,
        "text": "  <b>as written</b> ",
        "files": [{"name": "plan.pdf", "title": "Plan"}],
        "bot_profile": {"name": "helper", "app_id": "A1", "id": "B1"},
        "edited": {"user": ANA, "ts": "1772355600.000000"},
        "reactions": [{"name": "eyes", "users": [BEN], "count": 1}],
    }
    assert second == _msg(_at(DAY1, 10))


def test_parse_day_of_a_built_export_drops_the_export_only_fields() -> None:
    data = build_export(_fake())

    messages = parse_day(_member(data, f"design/{DAY1}.json"))

    assert [m["text"] for m in messages] == ["hello", "the plan", "same day"]
    assert all("blocks" not in m and "replies" not in m and "team" not in m for m in messages)
    assert messages[2]["parent_user_id"] == ANA


@pytest.mark.parametrize("raw", [b"{}", b"", b"null"])
def test_parse_day_refuses_anything_but_a_list(raw: bytes) -> None:
    with pytest.raises(ArchiveFormatError) as e:
        parse_day(raw)

    assert e.value.reason == "day_not_a_list"


def test_thread_index_keeps_the_roots_day_apart_from_its_reply_days() -> None:
    root = ts_of(_at(DAY1, 10))
    day1 = [
        _msg(_at(DAY1, 9)),
        _msg(_at(DAY1, 10), thread_ts=root),
        _msg(_at(DAY1, 11), thread_ts=root),
    ]
    day3 = [_msg(_at(DAY3, 8), thread_ts=root), _msg(_at(DAY3, 9), thread_ts=root)]

    assert thread_index([(DAY1, day1), (DAY3, day3)]) == {root: ThreadSpan(DAY1, (DAY1, DAY3))}


def test_thread_index_of_replies_whose_root_the_export_lacks() -> None:
    root = ts_of(_at(DAY1, 10))
    day2 = [_msg(_at(DAY2, 8), thread_ts=root)]
    day4 = [_msg(_at(DAY3 + timedelta(days=1), 8), thread_ts=root)]

    index = thread_index([(DAY3 + timedelta(days=1), day4), (DAY2, day2)])

    assert index == {root: ThreadSpan(None, (DAY2, DAY3 + timedelta(days=1)))}


def test_thread_index_of_a_root_with_no_reply_and_of_no_thread() -> None:
    root = ts_of(_at(DAY1, 10))

    assert thread_index([(DAY1, [_msg(_at(DAY1, 10), thread_ts=root)])]) == {
        root: ThreadSpan(DAY1, ())
    }
    assert thread_index([(DAY1, [_msg(_at(DAY1, 9))])]) == {}


def test_thread_index_of_a_built_export() -> None:
    data = build_export(_fake())
    plan = plan_members(_names(data))

    index = thread_index((d, parse_day(_member(data, m))) for d, m in plan.days["design"])

    assert index == {ts_of(_at(DAY1, 10)): ThreadSpan(DAY1, (DAY1, DAY3))}


def _root(at: datetime) -> dict[str, Any]:
    return _msg(at, thread_ts=ts_of(at))


@pytest.mark.parametrize(
    ("message", "since", "until", "expected"),
    [
        (_msg(datetime(2026, 3, 10, 8, tzinfo=UTC)), None, None, "live_window"),
        (_msg(datetime(2026, 3, 9, 23, 59, tzinfo=UTC)), None, None, None),
        (_msg(datetime(2026, 3, 11, 8, tzinfo=UTC)), None, None, "live_window"),
        (_root(datetime(2026, 3, 10, 8, tzinfo=UTC)), None, None, None),
        (_root(datetime(2026, 3, 10, 12, tzinfo=UTC)), None, None, "live_window"),
        (_root(datetime(2026, 3, 10, 11, 59, 59, tzinfo=UTC)), None, None, None),
        (_msg(datetime(2026, 3, 1, tzinfo=UTC)), datetime(2026, 3, 1, tzinfo=UTC), None, None),
        (
            _msg(datetime(2026, 2, 28, 23, 59, tzinfo=UTC)),
            datetime(2026, 3, 1, tzinfo=UTC),
            None,
            "outside_request",
        ),
        (
            _msg(datetime(2026, 3, 5, tzinfo=UTC)),
            None,
            datetime(2026, 3, 5, tzinfo=UTC),
            "outside_request",
        ),
        (
            _root(datetime(2026, 3, 4, 23, 59, tzinfo=UTC)),
            None,
            datetime(2026, 3, 5, tzinfo=UTC),
            None,
        ),
        (
            _root(datetime(2026, 3, 10, 12, tzinfo=UTC)),
            datetime(2026, 3, 11, tzinfo=UTC),
            None,
            "live_window",
        ),
    ],
    ids=[
        "unthreaded_on_the_floors_day",
        "unthreaded_the_day_before",
        "unthreaded_after_the_floor",
        "root_before_the_floor_on_its_day",
        "root_at_the_floor",
        "root_just_before_the_floor",
        "at_since",
        "before_since",
        "at_until",
        "root_before_until",
        "live_window_before_the_request",
    ],
)
def test_plan_message(
    message: dict[str, Any], since: datetime | None, until: datetime | None, expected: str | None
) -> None:
    assert plan_message(message, floor=FLOOR, since=since, until=until) == expected


def test_plan_message_refuses_a_reply_and_a_message_with_no_time() -> None:
    reply = _msg(_at(DAY1, 11), thread_ts=ts_of(_at(DAY1, 10)))

    with pytest.raises(ValueError):
        plan_message(reply, floor=FLOOR, since=None, until=None)
    with pytest.raises(ValueError):
        plan_message({"text": "x"}, floor=FLOOR, since=None, until=None)


def test_day_in_window_holds_from_the_floors_utc_day() -> None:
    assert day_in_window(date(2026, 3, 10), FLOOR)
    assert day_in_window(date(2026, 3, 11), FLOOR)
    assert not day_in_window(date(2026, 3, 9), FLOOR)


def _counts() -> ArchiveCounts:
    counts = ArchiveCounts(channels_found=3, days_total=9)
    counts.channel(DESIGN, "design")
    counts.add(DESIGN, None, 5, documents=2)
    counts.add(DESIGN, "live_window", 3)
    counts.channel(RANDOM, "random", "not_read_live", live_status="not_held")
    counts.not_read_days(RANDOM, "not_read_live", 4)
    counts.not_read_days("", "conversation_not_read", 2)
    counts.seen(datetime(2026, 3, 2, 9, tzinfo=UTC))
    counts.seen(datetime(2026, 3, 1, 9, 0, 0, 500_000, tzinfo=UTC))
    return counts


def test_archive_counts_add_up_per_reason_and_channel() -> None:
    counts = _counts()

    assert counts.messages == 8
    assert counts.documents == 2
    assert counts.skipped == {"live_window": 3}
    assert counts.not_read == {"not_read_live": 4, "conversation_not_read": 2}
    assert counts.by_channel[DESIGN].messages == 8
    assert counts.by_channel[DESIGN].documents == 2
    assert counts.by_channel[DESIGN].reason == ""
    assert counts.by_channel[RANDOM].days == 4
    assert counts.by_channel[RANDOM].messages == 0
    assert counts.by_channel[RANDOM].live_status == "not_held"
    assert "" not in counts.by_channel
    assert (counts.oldest_at, counts.newest_at) == (
        "2026-03-01T09:00:00.500Z",
        "2026-03-02T09:00:00.000Z",
    )


def test_not_read_days_leaves_the_message_counts_alone() -> None:
    counts = ArchiveCounts()

    counts.not_read_days(DESIGN, "member_too_large", 1)
    counts.not_read_days(DESIGN, "member_too_large", 2)

    assert counts.not_read == {"member_too_large": 3}
    assert counts.by_channel[DESIGN].days == 3
    assert counts.skipped == {}
    assert counts.messages == 0


def test_archive_counts_round_trip_keeping_keys_a_later_build_wrote() -> None:
    counts = _counts()
    body = json.loads(counts.to_json())
    body["error_reason"] = "bad_zip"
    body["by_channel"][DESIGN]["later"] = [1]

    again = ArchiveCounts.from_json(json.dumps(body))

    assert again.extra == {"error_reason": "bad_zip"}
    assert again.by_channel[DESIGN].extra == {"later": [1]}
    assert json.loads(again.to_json()) == body
    assert ArchiveCounts.from_json(counts.to_json()) == counts


def test_archive_counts_written_before_a_field_existed_read_it_as_empty() -> None:
    older = json.dumps(
        {
            "messages": 4,
            "skipped": {"rule": 4},
            "by_channel": {DESIGN: {"name": "design", "reason": ""}},
        }
    )

    counts = ArchiveCounts.from_json(older)

    assert counts.not_read == {}
    assert counts.days_read == 0
    assert counts.by_channel[DESIGN].days == 0
    assert counts.by_channel[DESIGN].live_status == ""
    assert ArchiveCounts.from_json("") == ArchiveCounts()
    assert ArchiveCounts.from_json("{}") == ArchiveCounts()


def test_archive_counts_refuse_json_that_is_no_object() -> None:
    with pytest.raises(ValueError):
        ArchiveCounts.from_json("[]")


def test_changed_channels_names_those_whose_reason_differs() -> None:
    preview = ArchiveCounts()
    preview.channel(DESIGN, "design")
    preview.channel(RANDOM, "random", "not_read_live")
    preview.channel(QUIET, "quiet", "archived")
    run = ArchiveCounts()
    run.channel(DESIGN, "design", "channel_private")
    run.channel(RANDOM, "random", "not_read_live")
    run.channel("C0123ABCH", "new", "channel_external")

    assert run.changed_channels(preview) == [DESIGN, QUIET, "C0123ABCH"]
