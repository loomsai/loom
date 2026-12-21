"""A `slack` source's pure rules: its addresses, Slack's message times, channel links,
the read floor, each channel's status and sync-state entry, the notice its admin posts
in each channel, and how a thread or a channel-day is rendered as a document with its
turn map. No I/O.

A document's address names the workspace (`team_id`), the channel and the thread's
first message (`slack://<team>/<channel>/<ts>`) or the UTC day of a channel's
unthreaded messages (`slack://<team>/<channel>/day/<YYYY-MM-DD>`). A Slack message time
(`ts`, `"1733234567.000100"`) is parsed exactly, never through a float.

A rendered document has one section per UTC day (`# 3 Dec 2026 UTC`) and one paragraph
per message, `<label> (HH:MM UTC): <text>`. A message's paragraph holds its text, then
each attachment that is not a link preview, then, when the text is empty, its blocks, at
most `MAX_MESSAGE_CHARS` of it. No title, heading or section path holds message text,
and no line of a message can start a heading, a fence or an HTML block: the section
path reaches every chunk, citation and parse.
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import parse_qs, urlsplit

from server.core.datetimes import parse_iso_aware
from server.core.hashing import sha256_text
from server.knowledge.domain.access_list import AccessList
from server.knowledge.domain.discussion import AuthorKind, ItemMeta, Participant, Turn, TurnMap
from server.memory.domain.lineage import item_time_of

if TYPE_CHECKING:  # source_rules imports this module
    from server.knowledge.domain.source_rules import Rule

ADDRESS_PREFIX = "slack://"
QUIET_S = 6 * 3600  # not a setting: how long a conversation stays quiet before it is mined
RELIST_S = 2 * 86400  # not a setting: leg 1 lists the last two UTC days again every turn
CHANNEL_STATUSES = (
    "ok",
    "channel_private",
    "channel_external",
    "archived",
    "not_in_channel",
    "channel_not_found",
    "channel_public",
    "not_a_channel",
)
# Statuses a turn never looks up again: only Read again starts the channel over.
STOPPED = frozenset(
    {
        "channel_private",
        "channel_external",
        "not_in_channel",
        "channel_not_found",
        "channel_public",
        "not_a_channel",
    }
)
# The privacy removal cause of a stopped channel's documents; the others keep theirs. A
# private source's channel that turns public, or that is a group direct message, changes
# its audience as a public one that turns private does.
REMOVAL_CAUSE = {
    "channel_private": "channel_change",
    "channel_external": "channel_change",
    "channel_public": "channel_change",
    "not_a_channel": "channel_change",
    "channel_not_found": "store_deleted",
}
# Who can find a channel's copies, which the notice names: every reader of the namespace
# for a public channel, the channel's current members, or every reader of the namespace
# for a private channel whose readers a person attested.
NOTICE_AUDIENCES = ("public", "members", "namespace")
# A private source's member list state of one channel: written, unread (any members page
# failed, so every copy admits nobody), or past `knowledge_source_acl_max_entries`.
ACL_STATES = ("ok", "unread", "members_over_limit")
# The message subtypes written; joins, topic changes and every other one are left out.
WRITTEN_SUBTYPES = frozenset({"", "bot_message", "file_share", "thread_broadcast", "me_message"})
TITLE_SEPARATOR = " · "
# The fields of a channel's sync-state entry, all strings: the item's `read_from` the
# entry was made for (another one makes it stale), the name and status the last check
# read, when a turn last saw the channel turn private or shared, where leg 1 lists from
# (`since`, a Slack ts), the exclusive top of the pending walk (`before`), when that walk
# and the last completed one started, whether a stopped channel's documents are all
# handed to removal (`removal` "done"), the ts of the oldest message Slack returned to the
# last completed walk (`oldest_seen`) and to the pending walk so far (`walk_oldest`), the
# highest top the pending walk listed from (`walk_top`), and how many stored copies below
# `oldest_seen` that walk kept (`beyond_api_window`, decimal). A channel a follow item
# reads also holds its state there (`follow`, one of FOLLOW_STATES; '' for a channel item),
# when the follow item first matched it (`followed_since`), when it began to wait for its
# notice (`pending_since`), the confirmation it is read under (`confirmed_at` and the
# notice's `notice_sha256`), and how many complete resolutions in a row missed it
# (`absent_resolutions`, decimal). A private source's channel also holds when its members
# were last read (`members_read_at`) and how many (`members_count`, decimal), and its
# member list state (`acl_state`, one of ACL_STATES).
ENTRY_DEFAULTS = {
    "read_from": "",
    "name": "",
    "status": "ok",
    "stopped_at": "",
    "since": "",
    "before": "",
    "walk_started_at": "",
    "walked_at": "",
    "removal": "",
    "oldest_seen": "",
    "walk_oldest": "",
    "walk_top": "",
    "beyond_api_window": "",
    "follow": "",
    "followed_since": "",
    "pending_since": "",
    "confirmed_at": "",
    "notice_sha256": "",
    "absent_resolutions": "0",
    "members_read_at": "",
    "members_count": "",
    "acl_state": "",
}
# A followed channel's states: waiting for its notice to be confirmed, read, stopped (the
# app left it or a pattern no longer matches; its copies retired), past the follow limit
# (`knowledge_source_follow_max_channels`; nothing new read, its copies kept), and read by
# an older source of the same workspace.
FOLLOW_STATES = ("pending_notice", "reading", "stopped", "follow_capped", "overlap")
# The follow keys, and the keys a followed channel that holds no walk keeps in the sync
# state (`stored_entry`).
_FOLLOW_KEYS = frozenset(
    {
        "follow",
        "followed_since",
        "pending_since",
        "confirmed_at",
        "notice_sha256",
        "absent_resolutions",
    }
)
_WALKLESS_KEYS = frozenset(
    {"name", "status", "removal", "follow", "followed_since", "pending_since", "absent_resolutions"}
)
_ACL_KEYS = frozenset({"members_read_at", "members_count", "acl_state"})
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_MAX_LABEL = 80  # not a setting: a speaker label fits one line
_FIRST_LINE = 200  # not a setting: ItemMeta.first_line's bound
MAX_MESSAGE_CHARS = 40_000  # not a setting: one message's share of a document's chunk window
_CUT_LINE = f"[message cut at {MAX_MESSAGE_CHARS:,} characters]"
# Keys of an attachment that previews a linked page: its words are the page's, not the
# message's, so it renders nothing.
_PREVIEW_KEYS = ("from_url", "original_url", "is_app_unfurl")
# The block types that render lines; any other is counted, by type, as skipped.
_RENDERED_BLOCKS = frozenset({"section", "header", "context", "rich_text"})
_TYPE_CHARS = 40  # not a setting: a skipped block type's name is kept to this many characters
_INDENTS = 8  # not a setting: the deepest list level rendered; a deeper one renders at it

# The scopes a participant rule's identifier needs, by its key's prefix (`speaker_key`).
RULE_SCOPES: dict[str, tuple[str, ...]] = {
    "email": ("users:read", "users:read.email"),
    "name": ("users:read",),
    "slack_id": (),
}
_TS_RE = re.compile(r"(\d{9,11})\.(\d{6})")
_EMOJI_RE = re.compile(r"[a-z0-9_+'-]{1,100}")
_PERMALINK_TS_RE = re.compile(r"p(\d{10})(\d{6})")
_TEAM_ID_RE = re.compile(r"T[A-Z0-9]{6,20}")
# The workspace (or Enterprise org) an app.slack.com link names.
_LINK_TEAM_RE = re.compile(r"[TE][A-Z0-9]{1,20}")
# A conversation's id: a channel's, a private group's or a direct message's.
CONVERSATION_RE = re.compile(r"[CDG][A-Z0-9]{6,20}")
# A mirrored copy's address ends in `#<source id>` (`mirror_uri`), which names no part.
_SOURCE_SUFFIX_RE = re.compile(r"#[0-9a-f-]{36}$")
SLACKBOT = "USLACKBOT"  # Slackbot's member id: its posts are never written
_DAY_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_NOT_A_CHANNEL = "not a channel link; link the channel (…/archives/C…)"


@dataclass(frozen=True)
class SlackAddress:
    team_id: str
    channel_id: str
    # A thread's first message; '' for a channel-day.
    thread_ts: str = ""
    # A channel-day's UTC day; None for a thread.
    day: date | None = None


@dataclass(frozen=True)
class SlackLink:
    host: str
    channel_id: str
    # The workspace an app.slack.com link names; '' for a workspace host's link.
    team_id: str = ""
    # The linked message, and its thread's first message for a reply's link.
    ts: str = ""
    thread_ts: str = ""


def thread_address(team_id: str, channel_id: str, thread_ts: str) -> str:
    return f"{ADDRESS_PREFIX}{team_id}/{channel_id}/{thread_ts}"


def day_address(team_id: str, channel_id: str, day: date) -> str:
    return f"{ADDRESS_PREFIX}{team_id}/{channel_id}/day/{day.isoformat()}"


def parse_address(uri: str) -> SlackAddress | None:
    """The parts of a Slack document's address, a mirrored copy's `#<source id>` left
    out, or None for any other address."""
    if not uri.startswith(ADDRESS_PREFIX):
        return None
    uri = _SOURCE_SUFFIX_RE.sub("", uri)
    parts = uri.removeprefix(ADDRESS_PREFIX).split("/")
    if len(parts) < 3 or not _TEAM_ID_RE.fullmatch(parts[0]):
        return None
    team, channel = parts[0], parts[1]
    if len(parts) == 3 and _TS_RE.fullmatch(parts[2]):
        return SlackAddress(team, channel, thread_ts=parts[2])
    if len(parts) == 4 and parts[2] == "day" and _DAY_RE.fullmatch(parts[3]):
        try:
            return SlackAddress(team, channel, day=date.fromisoformat(parts[3]))
        except ValueError:
            return None
    return None


def parse_ts(ts: str) -> datetime | None:
    """A Slack message time as a UTC datetime, to the microsecond; None when it is not one."""
    m = _TS_RE.fullmatch(ts)
    if m is None:
        return None
    seconds, micros = int(m.group(1)), int(m.group(2))
    return datetime.fromtimestamp(seconds, UTC) + timedelta(microseconds=micros)


def ts_of(at: datetime) -> str:
    """`at` as a Slack message time."""
    delta = at - datetime(1970, 1, 1, tzinfo=UTC)
    seconds = delta.days * 86400 + delta.seconds
    return f"{seconds}.{delta.microseconds:06d}"


def read_floor(read_from: str, backfill_days: int) -> datetime | None:
    """The earliest first-message time of a thread a channel reads: `backfill_days`
    before its `read_from`. None for a `read_from` that is no ISO time with an offset."""
    try:
        start = datetime.fromisoformat(read_from)
    except ValueError:
        return None
    if start.tzinfo is None:
        return None
    return start.astimezone(UTC) - timedelta(days=backfill_days)


def read_floor_days(backfill_days: int, retention_days: int) -> int:
    """How many days before today a channel added today is read back: the backfill
    window, or the source's retention when that is shorter (0: none)."""
    return min(backfill_days, retention_days) if retention_days > 0 else backfill_days


def channel_floor(read_from: str, backfill_days: int, cutoff: datetime | None) -> date | None:
    """The UTC day a channel's reading reaches back to: `backfill_days` before its
    `read_from`, never before the retention's `cutoff` (`Controls.cutoff`, None without
    retention). None for a `read_from` that is no ISO time with an offset."""
    floor = read_floor(read_from, backfill_days)
    if floor is None:
        return None
    return utc_day(max(floor, cutoff) if cutoff is not None else floor)


def channel_status(
    *,
    private: bool,
    external: bool,
    archived: bool,
    member: bool,
    private_source: bool = False,
    mpim: bool = False,
) -> str:
    """A channel's status from what Slack answered, the first that holds. A private
    source reads private channels only, never a group direct message (`mpim`); a public
    source public ones only."""
    if private_source:
        if mpim:
            return "not_a_channel"
        if not private:
            return "channel_public"
    elif private:
        return "channel_private"
    if external:
        return "channel_external"
    if archived:
        return "archived"
    if not member:
        return "not_in_channel"
    return "ok"


def channel_entry(stored: Mapping[str, Any] | None = None, **fields: str) -> dict[str, Any]:
    """A channel's sync-state entry: `fields`, else the stored string values, else the
    defaults. A key this build does not know (a later build's) is kept as stored."""
    kept = dict(stored or {})
    base = {k: (v if isinstance(v := kept.get(k), str) else d) for k, d in ENTRY_DEFAULTS.items()}
    return {**kept, **base, **fields}


def checked_entry(entry: Mapping[str, Any], status: str, name: str, at: str) -> dict[str, Any]:
    """A channel's entry with the status and name a check read (the stored name when it
    read none); one whose audience changed (turned private, public or shared) is
    stopped `at`, ISO UTC to the second."""
    changes = {"status": status, "name": name or entry["name"]}
    if REMOVAL_CAUSE.get(status) == "channel_change":
        changes["stopped_at"] = at
    return channel_entry(entry, **changes)


def stored_entry(entry: Mapping[str, Any]) -> dict[str, Any]:
    """A channel's entry as the sync state keeps it, `channel_entry` filling the defaults
    back when it is read. Every entry leaves out the follow keys at their defaults, so a
    channel item's stores none; a followed channel that holds no walk (waiting, stopped,
    an older source's, or past the follow limit before it was read) keeps only its name,
    status, removal and follow keys, and those only off their defaults, so thousands of
    them stay small. The member list keys are left out at their defaults too. A key this
    build does not know is kept."""
    entry = {k: v for k, v in entry.items() if k not in _ACL_KEYS or v != ENTRY_DEFAULTS[k]}
    follow = entry.get("follow")
    walkless = follow in ("pending_notice", "stopped", "overlap") or (
        follow == "follow_capped" and not entry.get("confirmed_at")
    )
    if walkless:
        return {
            k: v
            for k, v in entry.items()
            if k not in ENTRY_DEFAULTS or (k in _WALKLESS_KEYS and v != ENTRY_DEFAULTS[k])
        }
    return {k: v for k, v in entry.items() if k not in _FOLLOW_KEYS or v != ENTRY_DEFAULTS[k]}


def parse_link(url: str) -> SlackLink | str:
    """The channel, and message, a Slack link names; a str saying why it names no public
    channel. A workspace's `https://<ws>.slack.com/archives/<C…>[/p<16 digits>]` (with a
    reply's `?thread_ts=&cid=`) and `https://app.slack.com/client/<T…>/<C…>`."""
    try:
        parts = urlsplit(url if "://" in url else f"https://{url}")
    except ValueError:
        return "not a link"
    host = (parts.hostname or "").lower()
    if parts.scheme not in ("https", "http"):
        return "not a web link"
    segments = [s for s in parts.path.split("/") if s]
    if host == "app.slack.com":
        if (
            len(segments) != 3
            or segments[0] != "client"
            or not _LINK_TEAM_RE.fullmatch(segments[1])
        ):
            return _NOT_A_CHANNEL
        return _conversation(host, segments[2], team_id=segments[1])
    if not host.endswith(".slack.com"):
        return f"{host or 'no host'}: not a Slack workspace"
    if len(segments) < 2 or segments[0] != "archives":
        return _NOT_A_CHANNEL
    found = _conversation(host, segments[1])
    if isinstance(found, str) or len(segments) == 2:
        return found
    m = _PERMALINK_TS_RE.fullmatch(segments[2])
    if len(segments) > 3 or m is None:
        return _NOT_A_CHANNEL
    ts = f"{m.group(1)}.{m.group(2)}"
    thread = parse_qs(parts.query).get("thread_ts", [""])[0]
    return SlackLink(
        host, found.channel_id, ts=ts, thread_ts=thread if _TS_RE.fullmatch(thread) else ""
    )


def _conversation(host: str, value: str, *, team_id: str = "") -> SlackLink | str:
    conversation = value.upper()
    if not CONVERSATION_RE.fullmatch(conversation):
        return _NOT_A_CHANNEL
    if conversation.startswith("D"):
        return "a direct message is never read"
    if conversation.startswith("G"):
        return "a private channel is never read"
    return SlackLink(host, conversation, team_id=team_id)


def notice_text(
    *,
    backfill_days: int,
    namespace_title: str,
    retention_days: int = 0,
    optout_reaction: str = "",
    mining: bool = True,
    audience: str = "public",
) -> str:
    """The notice the person adding a channel posts in it before saying its members were
    told: what Loom reads and from when, who can search it, whether a language model
    reads it, how long it is kept, and how to have a thread excluded. It names the
    window, not a shorter retention's read floor: a retention cleared later, which asks
    nobody, must not read further back than the members were told. `audience` is one of
    NOTICE_AUDIENCES; a public channel's text stays as it is, so every recorded notice
    digest still matches."""
    what = "the public messages of this channel"
    who = (
        f"so that people and agents with access to {namespace_title} in Loom can search "
        "and cite them."
    )
    if audience == "members":
        what = "the messages of this private channel"
        who = (
            "so that its members can search and cite them in Loom. People who are not members "
            "of this channel cannot find them."
        )
    elif audience == "namespace":
        what = "the messages of this private channel"
        who = (
            f"so that people and agents with access to {namespace_title} in Loom can search "
            "and cite them, including people who are not members of this channel."
        )
    if backfill_days == 0:
        sentences = [f"Loom now reads {what} posted from now on, {who}"]
    else:
        window = "the day" if backfill_days == 1 else f"the {backfill_days} days"
        sentences = [
            f"Loom now reads {what}, including threads started in {window} before today, {who}"
        ]
    if mining:
        sentences.append("A language model reads them to find decisions.")
    # A copy older than every message Slack returns is kept: Slack's history may end above
    # it, and a deletion there looks the same as that end.
    deleted = (
        "removes any message deleted here unless it is older than every message Slack still shows."
    )
    if retention_days > 0:
        sentences.append(
            f"Loom keeps a thread for {retention_days} days after its last message, and {deleted}"
        )
    else:
        sentences.append(f"Loom keeps the messages, and {deleted}")
    if optout_reaction:
        sentences.append(
            f"To exclude a thread from Loom, add the :{optout_reaction}: reaction to its "
            "first message."
        )
    sentences.append(
        "To have a thread excluded or your words removed, reply to the person who posted this."
        " If you use Loom, you can also choose Ask to remove… on the thread."
    )
    return " ".join(sentences)


def permalink(team_url: str, channel_id: str, ts: str, thread_ts: str = "") -> str:
    """The link that opens a message: `<team url>archives/<channel>/p<ts without the dot>`,
    a reply's with its thread and channel. Built, never asked of Slack."""
    link = f"{team_url}archives/{channel_id}/p{ts.replace('.', '')}"
    if thread_ts and thread_ts != ts:
        link += f"?thread_ts={thread_ts}&cid={channel_id}"
    return link


@dataclass(frozen=True, slots=True)
class MemberIdentity:
    """What a private channel's member list needs of one member."""

    # The member's email, '' unless Slack says it is confirmed.
    email: str
    # Not a bot, not an app user and not deleted.
    human: bool


def member_access(members: Sequence[str], ids: Mapping[str, MemberIdentity]) -> AccessList:
    """The access list of a private channel's copies: the confirmed emails of its human
    members. A member whose identity was not read is left out, which narrows the list
    and never widens it. The list holds no `checked_at`: the source's listing row is the
    evidence it is current."""
    emails = {
        who.email for m in members if (who := ids.get(m)) is not None and who.human and who.email
    }
    return AccessList(emails=tuple(sorted(emails)))


def channel_prefix(team_id: str, channel_id: str) -> str:
    """The start of every address of one channel's documents, `/`-ended so a channel id
    that starts another's is never matched."""
    return f"{ADDRESS_PREFIX}{team_id}/{channel_id}/"


def iso_second(at: datetime) -> str:
    """A time as the Slack items and sync state store it: ISO UTC to the second."""
    return at.astimezone(UTC).replace(microsecond=0).isoformat()


def day_start(day: date) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=UTC)


def utc_day(at: datetime) -> date:
    return at.astimezone(UTC).date()


def _date_words(day: date) -> str:
    return f"{day.day} {_MONTHS[day.month - 1]} {day.year}"


def thread_title(channel_name: str, thread_ts: datetime) -> str:
    """`#design · thread started 14:02 UTC · 3 Dec 2026`: no message text."""
    at = thread_ts.astimezone(UTC)
    return TITLE_SEPARATOR.join(
        (f"#{channel_name}", f"thread started {at:%H:%M} UTC", _date_words(at.date()))
    )


def day_title(channel_name: str, day: date) -> str:
    """`#design · messages of 3 Dec 2026`: no message text."""
    return f"#{channel_name}{TITLE_SEPARATOR}messages of {_date_words(day)}"


def day_heading(day: date) -> str:
    """A rendered document's section heading of one UTC day: `# 3 Dec 2026 UTC`."""
    return f"# {_date_words(day)} UTC"


@dataclass(frozen=True, slots=True)
class Person:
    # A member (U…, W…) or bot (B…) id; '' for a webhook.
    store_id: str
    # The display name; the id when the name is unknown.
    name: str
    email: str = ""
    # A bot, app, integration or webhook account, never a person.
    non_human: bool = False


@dataclass(frozen=True, slots=True)
class Rendered:
    text: str
    turn_map: TurnMap
    # The first message's first line, at most 200 characters; never stored.
    first_line: str
    message_count: int
    first_at: datetime
    # The last written message's time: the item time.
    last_at: datetime
    # Each written message's ts, in order.
    message_ts: tuple[str, ...]
    # The newest `edited.ts` of a written message.
    newest_edit: datetime | None
    # The written messages whose attachments or blocks add a line to their text.
    rich_messages: int
    # Each block type a written message holds that renders nothing, and how many.
    skipped_block_types: dict[str, int]
    # A thread's starter, the writer of its parent message, by display name or a bot's
    # own; '' for a channel-day and for a starter only an id names.
    author: str = ""
    # The starter as an author rule reads them: their member or bot id (None for a
    # webhook) and whether no person wrote the parent; None for a channel-day.
    author_id: str | None = None
    author_non_human: bool | None = None


def ts_key(ts: str) -> tuple[int, int]:
    """A ts in exact order, (seconds, microseconds), never a float or a string; '' and
    anything unparsable first."""
    m = _TS_RE.fullmatch(ts)
    return (int(m.group(1)), int(m.group(2))) if m else (-1, -1)


def _ts(message: Mapping[str, Any]) -> str:
    return str(message.get("ts") or "")


def readable(message: Mapping[str, Any]) -> bool:
    """Whether a message is written: a kind of message people post, not hidden, not
    Slackbot's, with a time that parses."""
    return (
        str(message.get("subtype") or "") in WRITTEN_SUBTYPES
        and not message.get("hidden")
        and message.get("user") != SLACKBOT
        and parse_ts(_ts(message)) is not None
    )


MEMBER_RE = re.compile(r"[UW][A-Z0-9]{6,20}")  # a workspace member's id
_TOKEN_RE = re.compile(r"<([^<>\n]*)>")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_BLOCK_START = ("#", "<", "=", "-", ">", "```", "~~~")


def _written(messages: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return sorted((m for m in messages if readable(m)), key=lambda m: ts_key(_ts(m)))


def mentioned(messages: Sequence[Mapping[str, Any]]) -> set[str]:
    """The members whose names the written messages show: their authors and the members
    each one names (`_named`)."""
    found: set[str] = set()
    for m in _written(messages):
        user = str(m.get("user") or "")
        if MEMBER_RE.fullmatch(user):
            found.add(user)
        found |= _named(m)
    return found


class _Asked(Mapping[str, Person]):
    """A directory that knows no one and keeps each id a lookup asks it for: `in`, `[]`
    and `.get` all read a name through `__getitem__`."""

    def __init__(self) -> None:
        self.ids: set[str] = set()

    def __getitem__(self, key: str) -> Person:
        self.ids.add(key)
        raise KeyError(key)

    def __iter__(self) -> Iterator[str]:
        return iter(())

    def __len__(self) -> int:
        return 0


def _named(message: Mapping[str, Any]) -> set[str]:
    """The members a message's paragraph names: the ids its render (`_parts`) looks up, so
    a mention the render prints as it is (a `plain_text` object, a button) or never shows
    (a block under a text, the fallback of an attachment that shows more) is not one."""
    asked = _Asked()
    _parts(message, asked)
    return {m for m in asked.ids if MEMBER_RE.fullmatch(m)}


def _text(obj: Mapping[str, Any], key: str) -> str:
    value = obj.get(key)
    return value if isinstance(value, str) else ""


def _mappings(value: Any) -> list[Mapping[str, Any]]:
    """The objects of a list Slack sent; anything else in it, or no list, is none."""
    return [v for v in value if isinstance(v, Mapping)] if isinstance(value, list) else []


def _attachments(message: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """A message's attachments that are not link previews: the ones it renders."""
    found = _mappings(message.get("attachments"))
    return [a for a in found if not any(a.get(k) for k in _PREVIEW_KEYS)]


def _shown_blocks(container: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The blocks a message or an attachment renders: all of them under an empty text,
    else none. A client's message repeats its text as a block, which is never rendered."""
    if str(container.get("text") or "").strip():
        return []
    return _mappings(container.get("blocks"))


def _rendered_blocks(message: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    """The message's shown blocks and those of each attachment it renders."""
    return [
        *_shown_blocks(message),
        *(b for a in _attachments(message) for b in _shown_blocks(a)),
    ]


def _machine_authored(message: Mapping[str, Any], who: Person) -> bool:
    """Whether a bot, app, integration or webhook wrote the message, not a person."""
    return bool(message.get("bot_id")) or message.get("subtype") == "bot_message" or who.non_human


def _clean_label(value: str) -> str:
    return " ".join(_CONTROL_RE.sub("", value).split())[:_MAX_LABEL]


def _bot_label(message: Mapping[str, Any]) -> str:
    profile = message.get("bot_profile")
    name = profile.get("name") if isinstance(profile, Mapping) else ""
    return _clean_label(str(name or message.get("username") or ""))


def _author(message: Mapping[str, Any], people: Mapping[str, Person]) -> str:
    """Who wrote a message by name: the member as `people` names them or a bot by its own
    name; '' when only an id, or nothing, names them (`people` holds a member it could not
    read under their id)."""
    user = str(message.get("user") or "")
    if user not in people:
        return _bot_label(message)
    name = _clean_label(people[user].name)
    return "" if name == user else name


def _writer_id(message: Mapping[str, Any]) -> str:
    """Who wrote a message by id, whatever a directory knows of them: the member, else the
    bot; '' for a webhook. An app's message names both, and is its member's."""
    return str(message.get("user") or message.get("bot_id") or "")


def people_label(message: Mapping[str, Any], people: Mapping[str, Person]) -> Person:
    """Who wrote a message: their id (`_writer_id`, so an author or participant rule reads
    the same id whether a name was looked up or not), the member as `people` names them, a
    bot by its own name, the member id when no name is known, or `bot` for a webhook."""
    user, store_id = str(message.get("user") or ""), _writer_id(message)
    if user in people:
        known = people[user]
        label = _clean_label(known.name) or user
        return Person(store_id, label, known.email, known.non_human)
    if bot := _bot_label(message):
        return Person(store_id, bot, non_human=True)
    if user:
        return Person(store_id, _clean_label(user))
    return Person(store_id, "bot", non_human=True)


def _neutral(line: str) -> str:
    """A line that starts no heading, fence or HTML block: a backslash before the first
    character that would; a preformatted line keeps its indentation before it."""
    body = line.lstrip(" \t")
    if body.startswith(_BLOCK_START):
        return line[: len(line) - len(body)] + "\\" + body
    return line


def _token(inner: str, people: Mapping[str, Person]) -> str:
    target, _, label = inner.partition("|")
    if target.startswith("@"):
        member = target[1:]
        return "@" + (people[member].name if member in people else (label or member))
    if target.startswith("#"):
        return "#" + (label or target[1:])
    if target.startswith("!"):
        word = target[1:]
        if word in ("here", "channel", "everyone"):
            return "@" + word
        if word.startswith("subteam^"):
            return label or "@group"
        return label if word.startswith("date^") else (label or word)
    return f"{label} ({target})" if label else target


class _Line(NamedTuple):
    text: str
    # A line of preformatted code: its leading whitespace kept, and never dropped as a
    # repeat, since code repeats lines. A blank line of code is not kept: it would end
    # the message's paragraph.
    verbatim: bool = False


def _words(text: str, people: Mapping[str, Person]) -> str:
    """Slack markup as words: mentions and links as `_token` reads them, entities read."""
    text = _TOKEN_RE.sub(lambda m: _token(m.group(1), people), text)
    return text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")


def _lines(text: str) -> list[_Line]:
    """A text's lines, the text trimmed, each line's end trimmed, blank lines dropped."""
    return [_Line(line.rstrip()) for line in text.strip().splitlines() if line.strip()]


def _text_object(obj: Any, people: Mapping[str, Person]) -> str:
    """A block's text object as words: `mrkdwn` read as markup, `plain_text` as it is."""
    if not isinstance(obj, Mapping):
        return ""
    text = _text(obj, "text")
    return _words(text, people) if obj.get("type") == "mrkdwn" else text


def _inline(elements: Iterable[Mapping[str, Any]], people: Mapping[str, Person]) -> str:
    """Rich text elements as words: style marks dropped, a link as `_token` reads one."""
    out: list[str] = []
    for e in elements:
        kind = e.get("type")
        if kind == "link":
            url, label = _text(e, "url"), _text(e, "text")
            out.append(f"{label} ({url})" if label else url)
        elif kind == "user":
            member = _text(e, "user_id")
            out.append("@" + (people[member].name if member in people else member))
        elif kind == "usergroup":
            out.append("@group")
        elif kind == "channel":
            out.append("#" + _text(e, "channel_id"))
        elif kind == "emoji":
            out.append(f":{_text(e, 'name')}:")
        elif kind == "broadcast":
            out.append("@" + _text(e, "range"))
        elif kind == "date":
            out.append(_text(e, "fallback"))
        else:
            out.append(_text(e, "text"))
    return "".join(out)


def _rich_text_lines(element: Mapping[str, Any], people: Mapping[str, Person]) -> list[_Line]:
    """One element of a `rich_text` block as lines: a list's items marked `• ` or `1. `
    and indented by level, a quote's lines after `> `, preformatted code verbatim but for
    its blank lines, which would end the message's paragraph."""
    kind = element.get("type")
    inner = _mappings(element.get("elements"))
    if kind == "rich_text_preformatted":
        code = _inline(inner, people).split("\n")
        return [_Line(line.rstrip(), verbatim=True) for line in code if line.strip()]
    if kind == "rich_text_quote":
        return [_Line("> " + line.text) for line in _lines(_inline(inner, people))]
    if kind != "rich_text_list":
        return _lines(_inline(inner, people))
    indent = element.get("indent")
    pad = "  " * min(indent if isinstance(indent, int) and indent > 0 else 0, _INDENTS)
    offset = element.get("offset")
    first = (offset if isinstance(offset, int) and offset > 0 else 0) + 1
    out: list[_Line] = []
    for n, item in enumerate(inner, start=first):
        mark = f"{n}. " if element.get("style") == "ordered" else "• "
        for i, line in enumerate(_lines(_inline(_mappings(item.get("elements")), people))):
            out.append(_Line(pad + (mark if i == 0 else " " * len(mark)) + line.text))
    return out


def _block_lines(block: Mapping[str, Any], people: Mapping[str, Person]) -> list[_Line]:
    """One block as lines; a type outside `_RENDERED_BLOCKS` renders none."""
    kind = block.get("type")
    if kind == "section":
        objects = [block.get("text"), *_mappings(block.get("fields"))]
        return [line for o in objects for line in _lines(_text_object(o, people))]
    if kind == "header":
        return _lines(_text_object(block.get("text"), people))
    if kind == "context":
        texts = (_text_object(e, people) for e in _mappings(block.get("elements")))
        return _lines("  ".join(t for t in texts if t))
    if kind == "rich_text":
        elements = _mappings(block.get("elements"))
        return [line for e in elements for line in _rich_text_lines(e, people)]
    return []


def _attachment_lines(a: Mapping[str, Any], people: Mapping[str, Person]) -> list[_Line]:
    """An attachment as lines: its pretext, its title (with its link), its text, each field
    as `title: value` and its footer; its blocks when its text is empty. Its fallback is
    not among them: it renders only when they are none (`_parts`)."""
    title, link = _words(_text(a, "title"), people), _text(a, "title_link")
    lines = [
        *_lines(_words(_text(a, "pretext"), people)),
        *_lines(f"{title} ({link})" if title and link else title),
        *_lines(_words(_text(a, "text"), people)),
    ]
    for f in _mappings(a.get("fields")):
        named = (_words(_text(f, "title"), people), _words(_text(f, "value"), people))
        lines += _lines(": ".join(w for w in named if w))
    lines += _lines(_words(_text(a, "footer"), people))
    lines += [line for b in _shown_blocks(a) for line in _block_lines(b, people)]
    return lines


def _distinct(parts: Iterable[list[_Line]]) -> list[_Line]:
    """The parts' lines in order, less each line an earlier part already shows (an
    attachment's fallback that repeats the text). A part's own lines all stay, as written,
    and so does every line of code."""
    kept: list[_Line] = []
    shown: set[str] = set()
    for part in parts:
        kept += [line for line in part if line.verbatim or line.text.strip() not in shown]
        shown.update(line.text.strip() for line in part if not line.verbatim)
    return kept


def _bounded(lines: list[_Line]) -> list[str]:
    """The lines up to `MAX_MESSAGE_CHARS`, each counted with its line break; past it the
    line that does not fit is cut and `_CUT_LINE` follows. `[no text]` stands for none."""
    out: list[str] = []
    room = MAX_MESSAGE_CHARS
    for line in lines:
        if len(line.text) + 1 > room:
            head = line.text[: max(room - 1, 0)].rstrip()
            return [*out, head, _CUT_LINE] if head.strip() else [*out, _CUT_LINE]
        out.append(line.text)
        room -= len(line.text) + 1
    return out or ["[no text]"]


def _parts(message: Mapping[str, Any], people: Mapping[str, Person]) -> list[list[_Line]]:
    """A message's parts as lines: its text (mentions and links in words, entities read,
    one ` [file: name]` per file), then each attachment that is not a link preview (its
    fallback when it renders nothing else), then, when the text is empty, each of its
    blocks."""
    text = _words(str(message.get("text") or ""), people)
    for f in message.get("files") or []:
        name = (f.get("name") or f.get("title")) if isinstance(f, Mapping) else ""
        text += f" [file: {name}]" if name else " [file]"
    parts = [_lines(text)]
    for a in _attachments(message):
        parts.append(_attachment_lines(a, people) or _lines(_words(_text(a, "fallback"), people)))
    return parts + [_block_lines(b, people) for b in _shown_blocks(message)]


def _body(message: Mapping[str, Any], people: Mapping[str, Person]) -> list[str]:
    """A message as lines: its parts (`_parts`), less each line an earlier part shows (code
    never), bounded by `MAX_MESSAGE_CHARS`."""
    return _bounded(_distinct(_parts(message, people)))


def _rich_lines(message: Mapping[str, Any]) -> list[_Line]:
    """The lines a message's attachments and blocks add to its text, each member named by
    id, so no name is looked up; none for a message that renders only its text. A line
    that repeats an earlier one only once names are read (a pretext that spells out the
    name a mention in the text shows) counts as added here, and is not in the render."""
    if not (_attachments(message) or _shown_blocks(message)):
        return []
    text, *rest = _parts(message, {})
    return _distinct([text, *rest])[len(text) :]


def paragraph_prefix(label: str, said_at: datetime) -> str:
    """`<label> (HH:MM UTC): `, the start of a message's paragraph."""
    return f"{_clean_label(label)} ({said_at.astimezone(UTC):%H:%M} UTC): "


def message_text(content: str, turn: Turn) -> str:
    """One turn's text in `content`, without its speaker prefix."""
    paragraph = content[turn.char_start : turn.char_end]
    if turn.said_at is None:
        return paragraph
    marker = f" ({turn.said_at.astimezone(UTC):%H:%M} UTC): "
    at = paragraph.find(marker)
    return paragraph[at + len(marker) :] if at >= 0 else paragraph


def _edited_at(message: Mapping[str, Any]) -> datetime | None:
    edited = message.get("edited")
    return parse_ts(str(edited.get("ts") or "")) if isinstance(edited, Mapping) else None


class _Doc:
    """A document's text being built, block by block, with each block's offsets."""

    def __init__(self) -> None:
        self.parts: list[str] = []
        self.at = 0

    def add(self, block: str) -> tuple[int, int]:
        if self.parts:
            self.parts.append("\n\n")
            self.at += 2
        start = self.at
        self.parts.append(block)
        self.at += len(block)
        return start, self.at


def render(
    messages: Sequence[Mapping[str, Any]],
    *,
    item_type: str,
    channel_id: str,
    channel_name: str,
    team_url: str,
    thread_ts: str,
    people: Mapping[str, Person],
    drop: Callable[[Mapping[str, Any]], bool] | None = None,
    starter: Mapping[str, Any] | None = None,
) -> Rendered | None:
    """A thread (`thread_ts` its parent's) or a channel-day as a document and its turn
    map; None when no message is written. Messages `drop` refuses are left out. Each turn
    of a message a bot, app, integration or webhook wrote has author kind `bot`, any
    other `person`. `starter`: a thread's parent message, whether `messages` still hold
    it or retention cut it, whose writer is the thread's author (`Rendered.author`,
    `author_id`, `author_non_human`)."""
    written = [m for m in _written(messages) if drop is None or not drop(m)]
    if not written:
        return None
    doc, turns = _Doc(), []
    participants: list[Participant] = []
    index: dict[tuple[str, str], int] = {}
    day: date | None = None
    first_line = ""
    rich_messages = 0
    for n, m in enumerate(written, start=1):
        ts = _ts(m)
        said_at = parse_ts(ts) or datetime.min.replace(tzinfo=UTC)  # readable() parsed it
        if utc_day(said_at) != day:
            day = utc_day(said_at)
            doc.add(day_heading(day))
        who = people_label(m, people)
        key = (who.store_id, who.name if not who.store_id else "")
        if key not in index:
            index[key] = len(participants)
            participants.append(
                Participant(
                    who.name,
                    who.email,
                    who.store_id,
                    non_human=who.non_human,
                    store_kind="slack" if who.store_id else "",
                )
            )
        parts = _parts(m, people)
        kept = _distinct(parts)
        # Every line of the text stays, so any more were added by attachments or blocks.
        rich_messages += len(kept) > len(parts[0])
        lines = _bounded(kept)
        if n == 1:
            first_line = lines[0][:_FIRST_LINE]
        lines[0] = paragraph_prefix(who.name, said_at) + lines[0]
        start, end = doc.add("\n".join(_neutral(line) for line in lines))
        link = permalink(team_url, channel_id, ts, thread_ts)
        author: AuthorKind = "bot" if _machine_authored(m, who) else "person"
        turns.append(
            Turn(
                n,
                who.name,
                index[key],
                None,
                None,
                said_at,
                start,
                end,
                link,
                None,
                author_kind=author,
            )
        )
    times = [t.said_at for t in turns if t.said_at is not None]
    edits = [e for m in written if (e := _edited_at(m)) is not None]
    skipped = Counter(
        kind[:_TYPE_CHARS]
        for m in written
        for b in _rendered_blocks(m)
        if isinstance(kind := b.get("type"), str) and kind not in _RENDERED_BLOCKS
    )
    turn_map = TurnMap(
        "chat",
        item_type,
        times[-1],
        "turn",
        None,
        "",
        f"#{channel_name}",
        tuple(participants),
        tuple(turns),
        (),
        False,
    )
    starter_id: str | None = None
    starter_bot: bool | None = None
    if starter is not None:
        who = people_label(starter, people)
        starter_id, starter_bot = who.store_id or None, _machine_authored(starter, who)
    return Rendered(
        text="".join(doc.parts),
        turn_map=turn_map,
        first_line=first_line,
        message_count=len(written),
        first_at=times[0],
        last_at=times[-1],
        message_ts=tuple(_ts(m) for m in written),
        newest_edit=max(edits, default=None),
        rich_messages=rich_messages,
        skipped_block_types=dict(skipped),
        author=_author(starter, people) if starter is not None else "",
        author_id=starter_id,
        author_non_human=starter_bot,
    )


def shape(messages: Sequence[Mapping[str, Any]]) -> tuple[tuple[str, ...], datetime | None]:
    """The written messages' ts in order and their newest edit, rendering nothing."""
    written = _written(messages)
    edits = [e for m in written if (e := _edited_at(m)) is not None]
    return tuple(_ts(m) for m in written), max(edits, default=None)


def listing_sha256(title: str, messages: Sequence[Mapping[str, Any]]) -> str:
    """A channel-day's listing key: over its title and each written message's ts, author
    id, bot name, raw text and file names, and the lines its attachments and blocks add
    (`_rich_lines`), each length-prefixed; a message whose attachments and blocks add no
    line adds nothing more, so neither does a field that renders nothing (a colour, a
    button). No display name, edit mark or reaction, so an equal key needs no name lookup
    and no render."""
    digest = hashlib.sha256()

    def put(value: str) -> None:
        raw = value.encode()
        digest.update(f"{len(raw)}:".encode() + raw)

    put(title)
    for m in _written(messages):
        files = [f for f in m.get("files") or [] if isinstance(f, Mapping)]
        names = [str(f.get("name") or f.get("title") or "") for f in files]
        for value in (_ts(m), str(m.get("user") or ""), _bot_label(m), str(m.get("text") or "")):
            put(value)
        put("\x1f".join(names))
        if added := _rich_lines(m):
            put("\x1e" + "\n".join(line.text for line in added))
    return digest.hexdigest()


def text_sha256(title: str, text: str) -> str:
    """A written item's `text_sha256`, over its title and text: an equal one is not
    written again."""
    return sha256_text(f"{title}\n{text}")


def kept_metadata(
    metadata: Mapping[str, Any], title: str, text: str, turn_map: TurnMap
) -> dict[str, Any]:
    """A stored thread's metadata once retention cut its older messages from its text
    and map: its first kept message's time, the kept count and the new text's key, as a
    write of the kept messages stores them. The sync then rewrites it only when it
    changes, and retention selects it again only once another message passes."""
    times = [t.said_at for t in turn_map.turns if t.said_at is not None]
    first = min(times).isoformat() if times else metadata.get("source_first_message_at")
    return {
        **metadata,
        "source_first_message_at": first,
        "source_message_count": len(turn_map.turns),
        "text_sha256": text_sha256(title, text),
    }


def lost_content(
    *,
    prior_count: int,
    prior_last_ts: str,
    prior_read_at: str,
    message_ts: Sequence[str],
    newest_edit: datetime | None,
    moved: Collection[str] = (),
) -> bool:
    """Whether a rewrite lost what the stored version held: true unless it only
    appended. A stored message now a thread parent (`moved`) counts as kept: its text
    lives on in its thread. Unknown stored figures answer true, the side that purges."""
    last, read = parse_ts(prior_last_ts), parse_iso_aware(prior_read_at)
    if last is None or read is None:
        return True
    kept = sum(1 for ts in message_ts if (at := parse_ts(ts)) is not None and at <= last)
    kept += sum(
        1 for ts in set(moved) - set(message_ts) if (at := parse_ts(ts)) is not None and at <= last
    )
    if kept != prior_count:
        return True
    return newest_edit is not None and newest_edit > read


def stored_ts(turn_map: TurnMap) -> frozenset[str] | None:
    """Each turn's message ts, read exactly from its permalink; None when one does not
    parse."""
    found: set[str] = set()
    for turn in turn_map.turns:
        link = parse_link(turn.permalink)
        if isinstance(link, str) or not link.ts:
            return None
        found.add(link.ts)
    return frozenset(found)


def quiet_enough(revision: str, now: datetime) -> bool:
    """Whether a document's last message (its revision stamp) is QUIET_S old: mined only
    then. A stamp that does not parse does not wait."""
    at = parse_iso_aware(revision)
    return at is None or (now - at).total_seconds() >= QUIET_S


def day_meta(
    *,
    item_id: str,
    address: str,
    title: str,
    channel_id: str,
    channel_name: str,
    item_time: datetime | None,
) -> ItemMeta:
    """A channel-day as a whole: judged only by item-level rules and retention; its
    participants and title rules apply per message."""
    return ItemMeta(
        item_id=item_id,
        address=address,
        item_type="slack_channel_day",
        item_time=item_time,
        title=title,
        topic=f"#{channel_name}",
        participants_known=True,
        channel_id=channel_id,
        item_rules_only=True,
    )


def rendered_meta(
    rendered: Rendered,
    *,
    item_id: str,
    address: str,
    title: str,
    channel_id: str,
    channel_name: str,
    thread_ts: str,
    reactions: tuple[str, ...] = (),
) -> ItemMeta:
    """The rules' view of a written item: a thread's participants, first line and starter
    (the writer of its parent, whether retention's cut kept it or not), a channel-day as
    `day_meta` says."""
    if not thread_ts:
        return day_meta(
            item_id=item_id,
            address=address,
            title=title,
            channel_id=channel_id,
            channel_name=channel_name,
            item_time=rendered.last_at,
        )
    people = rendered.turn_map.participants
    return ItemMeta(
        item_id=item_id,
        address=address,
        item_type="slack_thread",
        item_time=rendered.last_at,
        title=title,
        topic=f"#{channel_name}",
        first_line=rendered.first_line,
        participant_emails=tuple(sorted({p.email for p in people if p.email})),
        participant_slack_ids=tuple(p.store_id for p in people if p.store_id),
        participant_names=tuple(p.name for p in people),
        participants_known=True,
        starts_at=rendered.first_at,
        channel_id=channel_id,
        thread_ts=thread_ts,
        reactions=reactions,
        author_id=rendered.author_id,
        author_non_human=rendered.author_non_human,
    )


# ---- what the source rules and the opt-out reaction read ------------------------------


def optout_name(raw: str | None) -> str:
    """An opt-out reaction as stored: colons and spaces stripped, lower-cased; '' for none."""
    return (raw or "").strip(" :").lower()


def valid_optout(name: str) -> bool:
    """Whether `name` (as `optout_name` answers it) is an emoji name Slack can answer."""
    return bool(_EMOJI_RE.fullmatch(name))


def reaction_names(message: Mapping[str, Any]) -> tuple[str, ...]:
    """The base names of a message's reactions (`thumbsup::skin-tone-2` is `thumbsup`), in
    Slack's order; () when the token lacks reactions:read, as Slack then answers none."""
    found: dict[str, None] = {}
    for r in message.get("reactions") or []:
        name = r.get("name") if isinstance(r, Mapping) else None
        if isinstance(name, str) and name:
            found[name.split("::", 1)[0]] = None
    return tuple(found)


def rule_scopes(rules: Iterable[Rule]) -> tuple[str, ...]:
    """The token scopes the participant rules among `rules` need, in RULE_SCOPES order."""
    kinds = {r.match_keys[0].split(":", 1)[0] for r in rules if r.kind == "participant"}
    needed = [s for kind, scopes in RULE_SCOPES.items() if kind in kinds for s in scopes]
    return tuple(dict.fromkeys(needed))


def listed_ids(parent: Mapping[str, Any]) -> set[str]:
    """The members a thread parent's listing names: its author, its repliers and the
    members its paragraph names (`_named`)."""
    return {*_repliers(parent), *_named(parent)}


def _repliers(parent: Mapping[str, Any]) -> list[str]:
    """The parent's author, then each member Slack lists as having replied, once each."""
    raw = parent.get("reply_users")
    replies = [str(u) for u in raw if isinstance(u, str)] if isinstance(raw, list) else []
    users = [str(parent.get("user") or ""), *replies]
    return [u for u in dict.fromkeys(users) if MEMBER_RE.fullmatch(u)]


def _all_repliers_listed(parent: Mapping[str, Any]) -> bool:
    """Whether the listing names every replier: as many as `reply_users_count` says. A
    parent with replies and no count, or an unreadable one, is never a complete list."""
    raw = parent.get("reply_users")
    listed = len(raw) if isinstance(raw, list) else 0
    count = parent.get("reply_users_count")
    if count is None:
        return not parent.get("reply_count")
    return isinstance(count, int) and listed >= count


def _people_fields(ids: Sequence[str], people: Mapping[str, Person]) -> dict[str, Any]:
    """A meta's participant fields for the members `ids`, named and mailed by `people`."""
    return {
        "participant_slack_ids": tuple(ids),
        "participant_emails": tuple(
            sorted({p.email for i in ids if (p := people.get(i)) is not None and p.email})
        ),
        "participant_names": tuple(people[i].name for i in ids if i in people),
    }


def listing_meta(
    parent: Mapping[str, Any],
    *,
    item_id: str,
    address: str,
    title: str,
    channel_id: str,
    channel_name: str,
    people: Mapping[str, Person],
) -> ItemMeta:
    """A thread as its listing says it, before its replies are read: its item time the
    newest reply's, its participants the author and the listed repliers, known only when
    Slack listed every replier, the first line of its first message and who wrote that."""
    ts = _ts(parent)
    latest = max(ts, str(parent.get("latest_reply") or ts), key=ts_key)
    who = people_label(parent, people)
    return ItemMeta(
        item_id=item_id,
        address=address,
        item_type="slack_thread",
        item_time=parse_ts(latest),
        title=title,
        topic=f"#{channel_name}",
        first_line=_body(parent, people)[0][:_FIRST_LINE],
        **_people_fields(_repliers(parent), people),
        participants_known=_all_repliers_listed(parent),
        starts_at=parse_ts(ts),
        channel_id=channel_id,
        thread_ts=ts,
        reactions=reaction_names(parent),
        author_id=who.store_id or None,
        author_non_human=_machine_authored(parent, who),
    )


def with_authors(
    meta: ItemMeta, messages: Sequence[Mapping[str, Any]], people: Mapping[str, Person]
) -> ItemMeta:
    """A thread's listing meta once every message was read: each author a participant."""
    authors = [str(m.get("user") or "") for m in _written(messages)]
    ids = [u for u in dict.fromkeys(authors) if MEMBER_RE.fullmatch(u)]
    return replace(meta, **_people_fields(ids, people), participants_known=True)


def message_meta(
    message: Mapping[str, Any],
    *,
    channel_id: str,
    channel_name: str,
    team_id: str,
    people: Mapping[str, Person],
    item_time: datetime | None,
) -> ItemMeta:
    """One unthreaded message of a channel-day as a thread of its own, as the rules and
    the reaction judge it: its author the only participant and its starter, its first
    line, its reactions, and the day's item time (retention never splits a day)."""
    ts = _ts(message)
    who = people_label(message, people)
    return ItemMeta(
        item_id=f"{channel_id}/{ts}",
        address=thread_address(team_id, channel_id, ts),
        item_type="slack_thread",
        item_time=item_time,
        title="",
        topic=f"#{channel_name}",
        first_line=_body(message, people)[0][:_FIRST_LINE],
        participant_emails=(who.email,) if who.email else (),
        participant_slack_ids=(who.store_id,) if who.store_id else (),
        participant_names=(who.name,),
        participants_known=True,
        starts_at=parse_ts(ts),
        channel_id=channel_id,
        thread_ts=ts,
        reactions=reaction_names(message),
        author_id=who.store_id or None,
        author_non_human=_machine_authored(message, who),
    )


def recheck_meta(copy: Mapping[str, str], *, channel_name: str) -> ItemMeta:
    """A stored thread as its copy alone says it, before a re-read: item rules and
    retention only (`item_rules_only`), so it records and counts nothing."""
    uri = str(copy.get("source_uri") or "")
    a = parse_address(uri)
    ts = a.thread_ts if a is not None else ""
    started = parse_ts(ts)
    return ItemMeta(
        item_id=str(copy.get("file_id") or ""),
        address=uri,
        item_type="slack_thread",
        item_time=parse_iso_aware(copy.get("source_revision")),
        title=thread_title(channel_name, started) if started is not None else "",
        topic=f"#{channel_name}",
        channel_id=a.channel_id if a is not None else "",
        thread_ts=ts,
        item_rules_only=True,
    )


def _first_line(content: str, turn: Turn) -> str:
    """A stored turn's first line, at most 200 characters; '' when the turn lies past
    `content` (a read of the document's head)."""
    if turn.char_end > len(content):
        return ""
    return message_text(content, turn).split("\n", 1)[0][:_FIRST_LINE]


def _participant(turn_map: TurnMap, turn: Turn) -> Participant | None:
    ref = turn.speaker_ref
    return turn_map.participants[ref] if 0 <= ref < len(turn_map.participants) else None


def stored_item_meta(
    *,
    uri: str,
    title: str,
    metadata: Mapping[str, Any],
    content: str,
    turn_map: TurnMap | None,
) -> ItemMeta:
    """A stored Slack document as the source rules judge it, from its address, `source_*`
    metadata, text and turn map at its live revision: a channel-day as `day_meta`; a
    thread with its participants, the first line of its first turn and its starter
    (`_stored_starter`), never a stored key. A thread without a map has no participant
    data."""
    channel_name = str(metadata.get("source_channel_name") or "")
    channel_id = str(metadata.get("source_channel_id") or "")
    item_id = str(metadata.get("ingested_from") or "")
    if metadata.get("source_item_type") == "slack_channel_day":
        return day_meta(
            item_id=item_id,
            address=uri,
            title=title,
            channel_id=channel_id,
            channel_name=channel_name,
            item_time=item_time_of(metadata),
        )
    turns = turn_map.turns if turn_map is not None else ()
    people = turn_map.participants if turn_map is not None else ()
    when = turn_map.item_time if turn_map is not None else None
    thread_ts = str(metadata.get("source_thread_ts") or "")
    author_id, bot = _stored_starter(turn_map, thread_ts)
    return ItemMeta(
        item_id=item_id,
        address=uri,
        item_type=str(metadata.get("source_item_type") or "slack_thread"),
        item_time=when or parse_iso_aware(metadata.get("source_revision")),
        title=title,
        topic=f"#{channel_name}",
        first_line=_first_line(content, turns[0]) if turns else "",
        participant_emails=tuple(sorted({p.email for p in people if p.email})),
        participant_slack_ids=tuple(p.store_id for p in people if p.store_id),
        participant_names=tuple(p.name for p in people),
        participants_known=turn_map is not None,
        starts_at=turns[0].said_at if turns else None,
        channel_id=channel_id,
        thread_ts=thread_ts,
        author_id=author_id,
        author_non_human=bot,
    )


def _stored_starter(turn_map: TurnMap | None, thread_ts: str) -> tuple[str | None, bool | None]:
    """Who started a stored thread, as an author rule reads it: the writer of its first
    turn when that turn is the parent message (its permalink's ts is the thread's), else
    (None, None), since retention's cut or a speaker's suppression left the parent out
    and its first turn is a reply."""
    if turn_map is None or not turn_map.turns or not thread_ts:
        return None, None
    first = turn_map.turns[0]
    link = parse_link(first.permalink)
    if isinstance(link, str) or link.ts != thread_ts:
        return None, None
    return turn_map.author_of(first)


def stored_part_metas(
    *,
    uri: str,
    title: str,
    metadata: Mapping[str, Any],
    content: str,
    turn_map: TurnMap | None,
) -> tuple[ItemMeta, ...]:
    """One meta per turn of a stored channel-day, as `message_meta` builds it in the
    turn: its ts read from the turn's permalink, its participant alone and its writer,
    its first line ('' past `content`), the day's item time. () for a thread, a day
    without a map, or a turn whose permalink does not parse: no part decides nothing."""
    if metadata.get("source_item_type") != "slack_channel_day" or turn_map is None:
        return ()
    team = str(metadata.get("source_team_id") or "")
    channel_id = str(metadata.get("source_channel_id") or "")
    topic = f"#{metadata.get('source_channel_name') or ''}"
    when = item_time_of(metadata)
    parts = []
    for turn in turn_map.turns:
        link = parse_link(turn.permalink)
        if isinstance(link, str) or not link.ts:
            return ()
        who = _participant(turn_map, turn)
        author_id, bot = turn_map.author_of(turn)
        parts.append(
            ItemMeta(
                item_id=f"{channel_id}/{link.ts}",
                address=thread_address(team, channel_id, link.ts),
                item_type="slack_thread",
                item_time=when,
                title="",
                topic=topic,
                first_line=_first_line(content, turn),
                participant_emails=(who.email,) if who and who.email else (),
                participant_slack_ids=(who.store_id,) if who and who.store_id else (),
                participant_names=(who.name if who else turn.speaker,),
                participants_known=True,
                starts_at=turn.said_at,
                channel_id=channel_id,
                thread_ts=link.ts,
                author_id=author_id,
                author_non_human=bot,
            )
        )
    return tuple(parts)


__all__ = [
    "ACL_STATES",
    "ADDRESS_PREFIX",
    "CHANNEL_STATUSES",
    "ENTRY_DEFAULTS",
    "MAX_MESSAGE_CHARS",
    "NOTICE_AUDIENCES",
    "QUIET_S",
    "RELIST_S",
    "REMOVAL_CAUSE",
    "RULE_SCOPES",
    "STOPPED",
    "TITLE_SEPARATOR",
    "WRITTEN_SUBTYPES",
    "MemberIdentity",
    "Person",
    "Rendered",
    "SlackAddress",
    "SlackLink",
    "channel_entry",
    "channel_floor",
    "channel_prefix",
    "channel_status",
    "checked_entry",
    "day_address",
    "day_heading",
    "day_meta",
    "day_start",
    "day_title",
    "iso_second",
    "listing_sha256",
    "listed_ids",
    "listing_meta",
    "lost_content",
    "member_access",
    "mentioned",
    "message_meta",
    "message_text",
    "notice_text",
    "optout_name",
    "paragraph_prefix",
    "parse_address",
    "parse_link",
    "parse_ts",
    "people_label",
    "permalink",
    "quiet_enough",
    "reaction_names",
    "read_floor",
    "read_floor_days",
    "readable",
    "recheck_meta",
    "render",
    "rendered_meta",
    "rule_scopes",
    "shape",
    "stored_entry",
    "stored_item_meta",
    "stored_part_metas",
    "stored_ts",
    "thread_address",
    "thread_title",
    "ts_key",
    "ts_of",
    "utc_day",
    "valid_optout",
    "with_authors",
]
