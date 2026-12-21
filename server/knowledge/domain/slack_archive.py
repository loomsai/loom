"""A `slack` source's workspace export, read: which members the export ZIP holds, its
channel and user lists, the workspace it belongs to, each channel's day files in day
order, a day file's messages reduced to the fields the renderer reads, each thread's
root day and reply days, and where a message falls against the channel's read floor and
an import's window. No I/O: `server/knowledge/app/archive_parts.py` reads the bytes.

The export holds `channels.json`, `users.json` and one folder per channel, named after
it, with one `YYYY-MM-DD.json` file per day that has a message. A reply sits in the file
of its own day, so a thread whose replies run over several days is found through the
thread index. When the export includes them, `groups.json`, `dms.json` and `mpims.json`
list the private, direct and multi-person conversations, whose folders no channel names:
those are counted and never read. Emails in `users.json` are dropped as it is parsed.

A list or day file that is no JSON list raises `ArchiveFormatError` with a code, never
the file's text.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, fields
from datetime import date, datetime
from typing import Any, Final, Literal

from server.core.datetimes import iso_utc_ms
from server.knowledge.domain.slack import (
    CONVERSATION_RE,
    MEMBER_RE,
    SLACKBOT,
    parse_ts,
    utc_day,
)

ARCHIVE_KINDS: Final = ("slack",)  # the source kinds whose export format this reads
MAX_ARCHIVE_PARTS: Final = 1024  # not a setting: the wire bound on an import's upload parts
# One member's compressed and inflated size, and the JSON values (arrays, objects, keys and
# scalars) it may hold. While json.loads builds a member, its text takes up to 8 times its
# bytes (once decoded and once in its strings, at 4 bytes a character when one is past
# U+FFFF) and each value up to about 110 bytes more: the two bound the reader's memory.
MEMBER_MAX_BYTES: Final = 64 * 2**20  # not a setting: the reader's stated memory bound
# 2,000,000 values take about 0.2 GiB once parsed. users.json holds about 100 values a
# person and channels.json one for each channel member, so about 20,000 people or about
# 2,000,000 channel memberships in all reach it. A member at both bounds holds about
# 0.77 GiB while it is parsed: its 64 MiB, 0.5 GiB of text and 0.2 GiB of values.
MEMBER_VALUES_MAX: Final = 2_000_000  # not a setting: the reader's stated memory bound
BY_CHANNEL_MAX: Final = 500  # not a setting: the channels one answer lists
# What a person does about an export past knowledge_source_archive_max_bytes: every
# surface that refuses one prints these words.
TOO_LARGE_REMEDY: Final = (
    "export a shorter date range, or ask an operator to raise knowledge_source_archive_max_bytes"
)

SkipReason = Literal[
    "live_window",
    "exists_live",
    "already_imported",
    "outside_request",
    "not_read_live",
    "channel_private",
    "channel_external",
    "channel_not_found",
    "archived",
    "not_in_channel",
    "state_unreadable",
    "conversation_not_read",
    "excluded",
    "rule",
    "opted_out",
    "retention",
    "answer_app_post",
    "secret_refused",
    "member_too_large",
    "root_not_in_archive",
    "source_full",
    "write_refused",
]

_DAY_MEMBER = re.compile(r"(?P<folder>[^/]+)/(?P<day>\d{4}-\d{2}-\d{2})\.json")
CHANNELS_JSON: Final = "channels.json"
USERS_JSON: Final = "users.json"
CONVERSATION_LISTS: Final = ("groups.json", "dms.json", "mpims.json")
# The message fields kept from a day file: what the renderer and the sync's checks read.
KEEP_KEYS: Final = frozenset(
    {
        "type",
        "subtype",
        "user",
        "text",
        "ts",
        "thread_ts",
        "reply_count",
        "reply_users",
        "reply_users_count",
        "latest_reply",
        "bot_id",
        "username",
        "app_id",
        "files",
        "bot_profile",
        "reactions",
        "hidden",
        "edited",
        "parent_user_id",
    }
)
# The keys kept of each nested object.
_FILE_KEYS = ("name", "title")
_BOT_KEYS = ("name", "app_id", "id")
_EDITED_KEYS = ("user", "ts")
_REACTION_KEYS = ("name", "users", "count")
_NAME_MAX = 80  # not a setting: the platform's channel name bound


class ArchiveFormatError(ValueError):
    """A list or day file that is no JSON list. `reason` is a code, never the file's text."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class MemberPlan:
    """The export's members by role, from their names alone."""

    prefix: str  # '' or the one folder the export was wrapped in, with its '/'
    channels_json: str | None
    users_json: str | None
    conversation_lists: tuple[str, ...]  # present, never read
    days: Mapping[str, tuple[tuple[date, str], ...]]  # folder -> (day, member), in day order
    ignored: int  # members matching no rule


@dataclass(frozen=True, slots=True)
class ArchiveChannel:
    channel_id: str
    name: str
    folder: str


@dataclass(frozen=True, slots=True)
class ArchiveUser:
    """A workspace member as `users.json` lists it, without the profile or its email."""

    user_id: str
    name: str
    display_name: str
    team_id: str
    is_bot: bool


@dataclass(frozen=True, slots=True)
class ArchiveLayout:
    channels: tuple[ArchiveChannel, ...]  # sorted by channel id
    days: Mapping[str, tuple[tuple[date, str], ...]]  # channel id -> (day, member)
    conversations_skipped: int  # day files of folders no channel names


@dataclass(frozen=True, slots=True)
class ThreadSpan:
    root_day: date | None  # the day file holding the root; None while the export shows none
    reply_days: tuple[date, ...]  # the day files holding its replies, ascending


ThreadIndex = Mapping[str, ThreadSpan]  # thread ts (the root's ts) -> its span


# The fields `ChannelCount.from_dict` reads as ints.
_CHANNEL_INTS = frozenset({"messages", "documents", "days"})


@dataclass(slots=True)
class ChannelCount:
    name: str
    reason: str = ""
    messages: int = 0
    documents: int = 0
    days: int = 0  # day files of this channel never read
    live_status: str = ""  # for not_read_live: not_held, or the source's follow status
    extra: dict[str, Any] = field(default_factory=dict)  # keys a later build wrote, kept as read

    def to_dict(self) -> dict[str, Any]:
        own = {f.name: getattr(self, f.name) for f in fields(self) if f.name != "extra"}
        return {**self.extra, **own}

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> ChannelCount:
        count = cls(name=str(raw.get("name") or ""))
        for key, value in raw.items():
            if key in _CHANNEL_INTS:
                setattr(count, key, int(value))
            elif key in ("reason", "live_status"):
                setattr(count, key, str(value))
            elif key != "name":
                count.extra[key] = value
        return count


# The fields `ArchiveCounts.from_json` reads as ints.
_COUNT_INTS = frozenset(
    {
        "channels_found",
        "channels_importable",
        "messages",
        "threads",
        "documents",
        "documents_held_live",
        "days_total",
        "days_read",
    }
)


@dataclass(slots=True)
class ArchiveCounts:
    """An import's figures. `skipped` counts messages per reason, from the day files read;
    `not_read` counts day files per reason that are never opened, so that `messages` is
    the sum of `skipped` and the messages written, and a skipped channel costs no read."""

    channels_found: int = 0
    channels_importable: int = 0
    messages: int = 0
    threads: int = 0
    documents: int = 0
    documents_held_live: int = 0
    days_total: int = 0  # the day files of the export's channels
    days_read: int = 0  # those the walk is past
    skipped: dict[str, int] = field(default_factory=dict)
    not_read: dict[str, int] = field(default_factory=dict)
    by_channel: dict[str, ChannelCount] = field(default_factory=dict)
    oldest_at: str = ""
    newest_at: str = ""
    extra: dict[str, Any] = field(default_factory=dict)  # keys a later build wrote, kept as read

    def channel(self, channel_id: str, name: str, reason: str = "", live_status: str = "") -> None:
        """Names a channel, with the reason it is skipped whole and its live status."""
        count = self._count(channel_id)
        count.name = name
        count.reason = reason or count.reason
        count.live_status = live_status or count.live_status

    def add(
        self, channel_id: str, reason: SkipReason | None, messages: int, *, documents: int = 0
    ) -> None:
        """Counts `messages` read in a channel, skipped for `reason` or else planned or
        written in `documents`."""
        self.messages += messages
        self.documents += documents
        if reason:
            self.skipped[reason] = self.skipped.get(reason, 0) + messages
        if channel_id:
            count = self._count(channel_id)
            count.messages += messages
            count.documents += documents

    def not_read_days(self, channel_id: str, reason: SkipReason, days: int) -> None:
        """Counts `days` day files never read for `reason`; '' names no channel."""
        self.not_read[reason] = self.not_read.get(reason, 0) + days
        if channel_id:
            self._count(channel_id).days += days

    def seen(self, at: datetime) -> None:
        """Widens the time span of the messages counted to `at`."""
        stamp = iso_utc_ms(at)  # one fixed-width form, so the strings order as the times do
        if not self.oldest_at or stamp < self.oldest_at:
            self.oldest_at = stamp
        if stamp > self.newest_at:
            self.newest_at = stamp

    def changed_channels(self, preview: ArchiveCounts) -> list[str]:
        """The channels whose reason differs from `preview`'s, sorted."""
        ids = self.by_channel.keys() | preview.by_channel.keys()
        return sorted(c for c in ids if _reason_of(self, c) != _reason_of(preview, c))

    def to_json(self) -> str:
        own: dict[str, Any] = {
            f.name: getattr(self, f.name)
            for f in fields(self)
            if f.name not in ("by_channel", "extra")
        }
        own["by_channel"] = {cid: c.to_dict() for cid, c in self.by_channel.items()}
        return json.dumps({**self.extra, **own}, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_json(cls, raw: str) -> ArchiveCounts:
        """Counts as `to_json` wrote them; '' reads as none, and a key this build does not
        know is kept in `extra`."""
        body = json.loads(raw) if raw else {}
        if not isinstance(body, dict):
            raise ValueError("archive counts are not a JSON object")
        counts = cls()
        for key, value in body.items():
            if key in _COUNT_INTS:
                setattr(counts, key, int(value))
            elif key in ("oldest_at", "newest_at"):
                setattr(counts, key, str(value))
            elif key in ("skipped", "not_read"):
                setattr(counts, key, {str(k): int(v) for k, v in value.items()})
            elif key == "by_channel":
                counts.by_channel = {str(c): ChannelCount.from_dict(v) for c, v in value.items()}
            else:
                counts.extra[key] = value
        return counts

    def _count(self, channel_id: str) -> ChannelCount:
        count = self.by_channel.get(channel_id)
        if count is None:
            count = self.by_channel[channel_id] = ChannelCount(name="")
        return count


def _reason_of(counts: ArchiveCounts, channel_id: str) -> str:
    found = counts.by_channel.get(channel_id)
    return found.reason if found else ""


def gib(n: int) -> str:
    """`n` bytes in GiB with one decimal, as a refusal of an export's size words it."""
    return f"{n / 2**30:.1f}"


def plan_members(names: Sequence[str]) -> MemberPlan:
    """The members' roles from their names. The export may be wrapped in one top-level
    folder, found by its `channels.json`; with no `channels.json` at the root or in exactly
    one such folder, `channels_json` is None."""
    names_set = frozenset(names)
    prefix = ""
    if CHANNELS_JSON not in names_set:
        wrapped = [n for n in names if n.count("/") == 1 and n.endswith("/" + CHANNELS_JSON)]
        if len(wrapped) == 1:
            prefix = wrapped[0].removesuffix(CHANNELS_JSON)
    found: dict[str, list[tuple[date, str]]] = {}
    lists: list[str] = []
    ignored = 0
    for name in names:
        inner = name[len(prefix) :] if name.startswith(prefix) else ""
        if inner in (CHANNELS_JSON, USERS_JSON):
            continue
        if inner in CONVERSATION_LISTS:
            lists.append(name)
            continue
        matched = _DAY_MEMBER.fullmatch(inner)
        day = _day(matched.group("day")) if matched else None
        if matched is None or day is None:
            ignored += 1
            continue
        found.setdefault(matched.group("folder"), []).append((day, name))
    return MemberPlan(
        prefix=prefix,
        channels_json=_held(prefix + CHANNELS_JSON, names_set),
        users_json=_held(prefix + USERS_JSON, names_set),
        conversation_lists=tuple(sorted(lists)),
        days={folder: tuple(sorted(held)) for folder, held in found.items()},
        ignored=ignored,
    )


def _held(name: str, names: frozenset[str]) -> str | None:
    return name if name in names else None


def _day(text: str) -> date | None:
    try:
        return date.fromisoformat(text)
    except ValueError:
        return None


def _json_list(raw: bytes) -> list[Any] | None:
    """`raw` as a JSON list, or None for anything else (bad UTF-8 and runaway nesting
    included)."""
    try:
        body = json.loads(raw)
    except (ValueError, RecursionError):
        return None
    return body if isinstance(body, list) else None


def _text(value: Any) -> str:
    return value if isinstance(value, str) else ""


def parse_channels(raw: bytes) -> list[ArchiveChannel]:
    """`channels.json`'s channels in file order. An entry whose id is no conversation id
    (`CONVERSATION_RE`, as live sync reads one) or whose name is not valid is left out, and
    a repeated id or name keeps its first entry, so each folder is one channel's."""
    entries = _json_list(raw)
    if entries is None:
        raise ArchiveFormatError("channels_not_a_list")
    out: list[ArchiveChannel] = []
    ids: set[str] = set()
    folders: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        cid, name = _text(entry.get("id")), _text(entry.get("name"))
        if not CONVERSATION_RE.fullmatch(cid) or not 0 < len(name) <= _NAME_MAX or "/" in name:
            continue
        if cid in ids or name in folders:
            continue
        ids.add(cid)
        folders.add(name)
        out.append(ArchiveChannel(channel_id=cid, name=name, folder=name))
    return out


def parse_users(raw: bytes) -> dict[str, ArchiveUser]:
    """`users.json`'s members by id, each id a member id (`MEMBER_RE`). Only the names, the
    workspace and the bot flag are read: the profile, and the email in it, never leave
    this function."""
    entries = _json_list(raw)
    if entries is None:
        raise ArchiveFormatError("users_not_a_list")
    out: dict[str, ArchiveUser] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        uid = _text(entry.get("id"))
        if not MEMBER_RE.fullmatch(uid) or uid in out:
            continue
        profile = entry.get("profile")
        profile = profile if isinstance(profile, dict) else {}
        name = _text(entry.get("name"))
        display = (
            _text(profile.get("display_name"))
            or _text(profile.get("real_name"))
            or _text(entry.get("real_name"))
            or name
        )
        out[uid] = ArchiveUser(
            user_id=uid,
            name=name,
            display_name=display,
            team_id=_text(entry.get("team_id")) or _text(profile.get("team")),
            # users.json lists Slackbot as a person.
            is_bot=entry.get("is_bot") is True or uid == SLACKBOT,
        )
    return out


def archive_team(users: Mapping[str, ArchiveUser]) -> str:
    """The workspace the export belongs to: the one team most of its people name. '' on a
    tie or when none names one, which matches no source."""
    teams = Counter(u.team_id for u in users.values() if u.team_id and not u.is_bot)
    top = teams.most_common(2)
    if not top or (len(top) == 2 and top[0][1] == top[1][1]):
        return ""
    return top[0][0]


def layout(plan: MemberPlan, channels: Sequence[ArchiveChannel]) -> ArchiveLayout:
    """Each channel's day files. A folder no channel names (a direct, multi-person or
    private conversation's) counts in `conversations_skipped`."""
    named = {c.folder for c in channels}
    return ArchiveLayout(
        channels=tuple(sorted(channels, key=lambda c: c.channel_id)),
        days={c.channel_id: plan.days.get(c.folder, ()) for c in channels},
        conversations_skipped=sum(len(d) for f, d in plan.days.items() if f not in named),
    )


def parse_day(raw: bytes) -> list[dict[str, Any]]:
    """A day file's messages with only `KEEP_KEYS`, each nested object reduced to the keys
    the renderer reads. An entry that is no object or has no valid `ts` is left out. The
    text is kept as written: the renderer escapes it as it does a live message's."""
    entries = _json_list(raw)
    if entries is None:
        raise ArchiveFormatError("day_not_a_list")
    out: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, dict) or parse_ts(_text(entry.get("ts"))) is None:
            continue
        kept = {k: v for k, v in entry.items() if k in KEEP_KEYS}
        _reduce_list(kept, "files", _FILE_KEYS)
        _reduce_list(kept, "reactions", _REACTION_KEYS)
        _reduce_object(kept, "bot_profile", _BOT_KEYS)
        _reduce_object(kept, "edited", _EDITED_KEYS)
        out.append(kept)
    return out


def _only(value: Mapping[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    return {k: value[k] for k in keys if k in value}


def _reduce_object(message: dict[str, Any], key: str, keys: tuple[str, ...]) -> None:
    if key not in message:
        return
    value = message[key]
    if isinstance(value, dict):
        message[key] = _only(value, keys)
    else:
        del message[key]


def _reduce_list(message: dict[str, Any], key: str, keys: tuple[str, ...]) -> None:
    if key not in message:
        return
    value = message[key]
    if isinstance(value, list):
        message[key] = [_only(v, keys) for v in value if isinstance(v, dict)]
    else:
        del message[key]


def thread_index(days: Iterable[tuple[date, Sequence[Mapping[str, Any]]]]) -> ThreadIndex:
    """For each thread the day files show, the day of its root and the days of its replies.
    The root's day stays apart from the reply days, so a thread whose root the export lacks
    reads `root_day` None."""
    roots: dict[str, date] = {}
    replies: dict[str, set[date]] = {}
    for day, messages in days:
        for m in messages:
            thread_ts = _text(m.get("thread_ts"))
            if not thread_ts:
                continue
            held = replies.setdefault(thread_ts, set())
            if thread_ts == m.get("ts"):
                roots[thread_ts] = min(day, roots.get(thread_ts, day))
            else:
                held.add(day)
    return {
        ts: ThreadSpan(root_day=roots.get(ts), reply_days=tuple(sorted(held)))
        for ts, held in replies.items()
    }


def plan_message(
    m: Mapping[str, Any], *, floor: datetime, since: datetime | None, until: datetime | None
) -> SkipReason | None:
    """Why an unthreaded message or a thread's root is not imported, or None.

    The floor's whole UTC day belongs to live sync, which holds that day's channel-day from
    the floor on, so an unthreaded message on it or later is `live_window`. A root before
    the floor imports whole with its replies; one at or after it is `live_window`. Then the
    request's window, half-open: before `since` or at or after `until` is `outside_request`.
    A reply is planned with its root, never alone, so passing one raises."""
    ts = _text(m.get("ts"))
    at = parse_ts(ts)
    if at is None:
        raise ValueError("a message with no valid ts")
    thread_ts = _text(m.get("thread_ts"))
    if thread_ts and thread_ts != ts:
        raise ValueError("a reply is planned with its thread's root")
    live = at >= floor if thread_ts else day_in_window(utc_day(at), floor)
    if live:
        return "live_window"
    if (since is not None and at < since) or (until is not None and at >= until):
        return "outside_request"
    return None


def day_in_window(d: date, floor: datetime) -> bool:
    """Whether a day is live sync's: the floor's UTC day and every later one."""
    return d >= utc_day(floor)
