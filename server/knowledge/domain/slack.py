"""A `slack` source's pure rules: its addresses, Slack's message times, channel links,
the read floor, each channel's status and sync-state entry, the notice its admin posts
in each channel, and how a thread or a channel-day is rendered as a document with its
turn map. No I/O.

A document's address names the workspace (`team_id`), the channel and the thread's
first message (`slack://<team>/<channel>/<ts>`) or the UTC day of a channel's
unthreaded messages (`slack://<team>/<channel>/day/<YYYY-MM-DD>`). A Slack message time
(`ts`, `"1733234567.000100"`) is parsed exactly, never through a float.

A rendered document has one section per UTC day (`# 3 Dec 2026 UTC`) and one paragraph
per message, `<label> (HH:MM UTC): <text>`. No title, heading or section path holds
message text, and no line of a message can start a heading, a fence or an HTML block:
the section path reaches every chunk, citation and parse.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

from server.knowledge.domain.discussion import ItemMeta, Participant, Turn, TurnMap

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
)
# Statuses a turn never looks up again: only Read again starts the channel over.
STOPPED = frozenset({"channel_private", "channel_external", "not_in_channel", "channel_not_found"})
# The privacy removal cause of a stopped channel's documents; the others keep theirs.
REMOVAL_CAUSE = {
    "channel_private": "channel_change",
    "channel_external": "channel_change",
    "channel_not_found": "store_deleted",
}
# The message subtypes written; joins, topic changes and every other one are left out.
WRITTEN_SUBTYPES = frozenset({"", "bot_message", "file_share", "thread_broadcast", "me_message"})
TITLE_SEPARATOR = " · "
# The fields of a channel's sync-state entry, all strings: the item's `read_from` the
# entry was made for (another one makes it stale), the name and status the last check
# read, when a turn last saw the channel turn private or shared, where leg 1 lists from
# (`since`, a Slack ts), the exclusive top of the pending walk (`before`), when that walk
# and the last completed one started, and whether a stopped channel's documents are all
# handed to removal (`removal` "done").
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
}
_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")
_MAX_LABEL = 80  # not a setting: a speaker label fits one line
_FIRST_LINE = 200  # not a setting: ItemMeta.first_line's bound

_TS_RE = re.compile(r"(\d{9,11})\.(\d{6})")
_PERMALINK_TS_RE = re.compile(r"p(\d{10})(\d{6})")
_TEAM_ID_RE = re.compile(r"T[A-Z0-9]{6,20}")
# The workspace (or Enterprise org) an app.slack.com link names.
_LINK_TEAM_RE = re.compile(r"[TE][A-Z0-9]{1,20}")
_CONVERSATION_RE = re.compile(r"[CDG][A-Z0-9]{6,20}")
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
    """The parts of a Slack document's address, or None for any other address."""
    if not uri.startswith(ADDRESS_PREFIX):
        return None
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


def channel_status(*, private: bool, external: bool, archived: bool, member: bool) -> str:
    """A channel's status from what Slack answered, the first that holds."""
    if private:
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
    if not _CONVERSATION_RE.fullmatch(conversation):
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
) -> str:
    """The notice the person adding a channel posts in it before saying its members were
    told: what Loom reads and from when, who can search it, whether a language model
    reads it, how long it is kept, and how to have a thread excluded."""
    who = (
        f"so that people and agents with access to {namespace_title} in Loom can search "
        "and cite them."
    )
    if backfill_days == 0:
        sentences = [
            f"Loom now reads the public messages of this channel posted from now on, {who}"
        ]
    else:
        window = "the day" if backfill_days == 1 else f"the {backfill_days} days"
        sentences = [
            "Loom now reads the public messages of this channel, including threads started "
            f"in {window} before today, {who}"
        ]
    if mining:
        sentences.append("A language model reads them to find decisions.")
    if retention_days > 0:
        sentences.append(
            f"Loom keeps a thread for {retention_days} days after its last message, and "
            "removes any message deleted here."
        )
    else:
        sentences.append(
            "Loom keeps the messages while they are in Slack, and removes any message deleted here."
        )
    if optout_reaction:
        sentences.append(
            f"To exclude a thread from Loom, add the :{optout_reaction}: reaction to its "
            "first message."
        )
    sentences.append(
        "To have a thread excluded or your words removed, reply to the person who posted this."
    )
    return " ".join(sentences)


def permalink(team_url: str, channel_id: str, ts: str, thread_ts: str = "") -> str:
    """The link that opens a message: `<team url>archives/<channel>/p<ts without the dot>`,
    a reply's with its thread and channel. Built, never asked of Slack."""
    link = f"{team_url}archives/{channel_id}/p{ts.replace('.', '')}"
    if thread_ts and thread_ts != ts:
        link += f"?thread_ts={thread_ts}&cid={channel_id}"
    return link


def channel_prefix(team_id: str, channel_id: str) -> str:
    """The start of every address of one channel's documents, `/`-ended so a channel id
    that starts another's is never matched."""
    return f"{ADDRESS_PREFIX}{team_id}/{channel_id}/"


def aware(stored: Any) -> datetime | None:
    """A stored ISO time with its offset, in UTC; None for anything else."""
    try:
        at = datetime.fromisoformat(str(stored or ""))
    except ValueError:
        return None
    return at.astimezone(UTC) if at.tzinfo is not None else None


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
        and message.get("user") != "USLACKBOT"
        and parse_ts(_ts(message)) is not None
    )


_MEMBER_RE = re.compile(r"[UW][A-Z0-9]{6,20}")
_MENTION_RE = re.compile(r"<@([UW][A-Z0-9]{6,20})(?:\|[^>]*)?>")
_TOKEN_RE = re.compile(r"<([^<>\n]*)>")
_CONTROL_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")
_BLOCK_START = ("#", "<", "=", "-", ">", "```", "~~~")


def _written(messages: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    return sorted((m for m in messages if readable(m)), key=lambda m: ts_key(_ts(m)))


def mentioned(messages: Sequence[Mapping[str, Any]]) -> set[str]:
    """The members whose names the written messages show: authors and `<@U…>` mentions."""
    found: set[str] = set()
    for m in _written(messages):
        user = str(m.get("user") or "")
        if _MEMBER_RE.fullmatch(user):
            found.add(user)
        found.update(_MENTION_RE.findall(str(m.get("text") or "")))
    return found


def _clean_label(value: str) -> str:
    return " ".join(_CONTROL_RE.sub("", value).split())[:_MAX_LABEL]


def _bot_label(message: Mapping[str, Any]) -> str:
    profile = message.get("bot_profile")
    name = profile.get("name") if isinstance(profile, Mapping) else ""
    return _clean_label(str(name or message.get("username") or ""))


def people_label(message: Mapping[str, Any], people: Mapping[str, Person]) -> Person:
    """Who wrote a message: the member as `people` names them, a bot by its own name, the
    member id when no name is known, or `bot` for a webhook."""
    user = str(message.get("user") or "")
    if user in people:
        known = people[user]
        return Person(known.store_id, _clean_label(known.name) or user, known.email)
    if bot := _bot_label(message):
        return Person(str(message.get("bot_id") or ""), bot)
    if user:
        return Person(user, _clean_label(user))
    return Person(str(message.get("bot_id") or ""), "bot")


def _neutral(line: str) -> str:
    """A line that starts no heading, fence or HTML block: a backslash before the first
    character that would."""
    body = line.lstrip(" ")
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


def _body(message: Mapping[str, Any], people: Mapping[str, Person]) -> list[str]:
    """A message's text as lines: mentions and links in words, entities read, one
    ` [file: name]` per file, `[no text]` when empty, blank lines dropped."""
    text = _TOKEN_RE.sub(lambda m: _token(m.group(1), people), str(message.get("text") or ""))
    text = text.replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
    for f in message.get("files") or []:
        name = (f.get("name") or f.get("title")) if isinstance(f, Mapping) else ""
        text += f" [file: {name}]" if name else " [file]"
    lines = [line.rstrip() for line in text.strip().splitlines() if line.strip()]
    return lines or ["[no text]"]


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
) -> Rendered | None:
    """A thread (`thread_ts` its parent's) or a channel-day as a document and its turn
    map; None when no message is written. Messages `drop` refuses are left out."""
    written = [m for m in _written(messages) if drop is None or not drop(m)]
    if not written:
        return None
    doc, turns = _Doc(), []
    participants: list[Participant] = []
    index: dict[tuple[str, str], int] = {}
    day: date | None = None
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
            participants.append(Participant(who.name, who.email, who.store_id))
        lines = _body(m, people)
        lines[0] = paragraph_prefix(who.name, said_at) + lines[0]
        start, end = doc.add("\n".join(_neutral(line) for line in lines))
        link = permalink(team_url, channel_id, ts, thread_ts)
        turns.append(Turn(n, who.name, index[key], None, None, said_at, start, end, link, None))
    times = [t.said_at for t in turns if t.said_at is not None]
    edits = [e for m in written if (e := _edited_at(m)) is not None]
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
    return Rendered(
        text="".join(doc.parts),
        turn_map=turn_map,
        first_line=_body(written[0], people)[0][:_FIRST_LINE],
        message_count=len(written),
        first_at=times[0],
        last_at=times[-1],
        message_ts=tuple(_ts(m) for m in written),
        newest_edit=max(edits, default=None),
    )


def shape(messages: Sequence[Mapping[str, Any]]) -> tuple[tuple[str, ...], datetime | None]:
    """The written messages' ts in order and their newest edit, rendering nothing."""
    written = _written(messages)
    edits = [e for m in written if (e := _edited_at(m)) is not None]
    return tuple(_ts(m) for m in written), max(edits, default=None)


def listing_sha256(title: str, messages: Sequence[Mapping[str, Any]]) -> str:
    """A channel-day's listing key: over its title and each written message's ts, author
    id, bot name, raw text and file names, each length-prefixed. No display name, edit
    mark or reaction, so an equal key needs no name lookup and no render."""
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
    return digest.hexdigest()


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
    last, read = parse_ts(prior_last_ts), aware(prior_read_at)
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
    at = aware(revision)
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
    """The rules' view of a written item: a thread's participants and first line, a
    channel-day as `day_meta` says."""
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
    )


__all__ = [
    "ADDRESS_PREFIX",
    "CHANNEL_STATUSES",
    "ENTRY_DEFAULTS",
    "QUIET_S",
    "RELIST_S",
    "REMOVAL_CAUSE",
    "STOPPED",
    "TITLE_SEPARATOR",
    "WRITTEN_SUBTYPES",
    "Person",
    "Rendered",
    "SlackAddress",
    "SlackLink",
    "aware",
    "channel_entry",
    "channel_prefix",
    "channel_status",
    "day_address",
    "day_heading",
    "day_meta",
    "day_start",
    "day_title",
    "iso_second",
    "listing_sha256",
    "lost_content",
    "mentioned",
    "message_text",
    "notice_text",
    "paragraph_prefix",
    "parse_address",
    "parse_link",
    "parse_ts",
    "people_label",
    "permalink",
    "quiet_enough",
    "read_floor",
    "readable",
    "render",
    "rendered_meta",
    "shape",
    "stored_ts",
    "thread_address",
    "thread_title",
    "ts_key",
    "ts_of",
    "utc_day",
]
