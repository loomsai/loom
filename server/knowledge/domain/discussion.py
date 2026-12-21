"""The discussion contract (docs/architecture/discussion-contract.md): what a meeting or a
chat is to Loom beside its text. Pure: no I/O.

A turn is one speaker's contiguous speech or one chat message, never a sync pass. A
document's turn map holds, per turn, its speaker, its offsets into the recording, its
UTC time and its char range in the document's unchanged text; per revision, its
participants, topic, recording start and passcode-free link. Char offsets count Unicode
code points of the document text (Python string indices), never UTF-16 units or bytes.
"""

from __future__ import annotations

import re
import unicodedata
from bisect import bisect_right
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Any, Literal, Protocol, get_args
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from server.core.evidence import AuthorRef, clean_iso
from server.knowledge.domain import source_fields
from server.knowledge.domain.citations import compared_text

if TYPE_CHECKING:
    from server.knowledge.domain.media import TranscribedBy

Kind = Literal["meeting", "chat"]
TimePrecision = Literal["turn", "marker", "section"]
KINDS: tuple[Kind, ...] = get_args(Kind)
TIME_PRECISIONS: tuple[TimePrecision, ...] = get_args(TimePrecision)
ITEM_TYPES = (
    "meeting_transcript",
    "slack_thread",
    "slack_channel_day",
    "issue_thread",
    "email_thread",
    "other_document",
)
# The item types of a written thread whose turns are its messages: chat discussions,
# whatever store they come from.
THREAD_ITEM_TYPES = ("issue_thread", "email_thread")
# The item types whose participants' store ids are Slack member ids.
SLACK_ITEM_TYPES = frozenset({"slack_thread", "slack_channel_day"})
# Who wrote a turn: a person, a bot (an integration, app or webhook account) or an agent.
AuthorKind = Literal["person", "bot", "agent"]
AUTHOR_KINDS: tuple[AuthorKind, ...] = get_args(AuthorKind)
# The prefixes of a speaker key, each a kind a person hash takes.
SpeakerKeyKind = Literal["email", "slack_id", "name", "uid"]
# The source kinds whose map builders set `Participant.store_kind`: a participant's store
# id under one of them is an upstream author id, keyed `uid:<kind>:<id>`.
UID_KINDS: tuple[str, ...] = ("slack",)
MAX_HIT_TURNS = 20  # not a setting: wire contract, the cited turns one hit may list
# The author a hit names for a passage with no speaker label.
UNKNOWN_AUTHOR = "unknown"
# not a setting: a written thread's text stays under the document upload bound of 4,000,000 bytes.
DOCUMENT_MAX_BYTES = 3_900_000
TURNS_PAGE = 200  # not a setting: wire contract, the turns one knowledge.get page lists
TURNS_CURSOR_CHARS = 512  # not a setting: wire bound of knowledge.get's turns_cursor
# Query parameters a recording link never keeps: a passcode or a credential in the URL.
PASSCODE_PARAMS = frozenset(
    {"pwd", "passcode", "password", "pass", "pw", "tk", "token", "access_token", "key"}
)
_PASSCODE_FRAGMENTS = ("pwd=", "passcode=")


@dataclass(frozen=True, slots=True)
class Participant:
    name: str
    email: str  # lower-cased; '' when none
    store_id: str  # the store's user id (a Zoom user, a Slack member); '' when none
    # A bot, app, integration or webhook account, never a person; not a speaker key.
    non_human: bool = False
    # The source kind `store_id` is an upstream author id of (one of UID_KINDS); '' when
    # the map's builder keeps none.
    store_kind: str = ""
    # The last editor of a passage another author created, and of no passage of their own
    # there: the source attributes the edit to that passage's author.
    edits_unattributed: bool = False

    @property
    def upstream_id(self) -> str:
        """`<store_kind>:<store_id>` when the store id is an upstream author id (its kind
        one of UID_KINDS), else ''."""
        if self.store_id and self.store_kind in UID_KINDS:
            return f"{self.store_kind}:{self.store_id}"
        return ""


@dataclass(frozen=True, slots=True)
class Turn:
    turn_id: int  # index + 1, stable within one revision
    speaker: str  # the label as the text shows it; '' when none
    speaker_ref: int  # index into TurnMap.participants; -1 when unknown or ambiguous
    # From the start of the turn's own recording file (a Meet export: its time marker);
    # None for chat and at `section` precision.
    offset_start_ms: int | None
    offset_end_ms: int | None  # the same file; None for chat, `marker` and `section`
    said_at: datetime | None  # UTC; chat: the message time; meeting: recording start + offset
    char_start: int  # the paragraph's start in the text, speaker label included
    char_end: int  # exclusive
    permalink: str  # chat only
    asr_confidence: float | None
    # The 1-based recording file the turn's words come from; 1 for a single recording,
    # 0 for chat and Meet exports, which name no file.
    recording_file: int = 0
    # One of AUTHOR_KINDS; '' when the store does not say (a meeting, a map written before
    # the author was kept).
    author_kind: AuthorKind | Literal[""] = ""


@dataclass(frozen=True, slots=True)
class TurnMap:
    kind: Kind
    item_type: str
    item_time: datetime | None
    time_precision: TimePrecision
    recording_start: datetime | None
    recording_link: str  # passcode-free; '' when off or absent
    topic: str  # the one home of a meeting's topic
    participants: tuple[Participant, ...]
    turns: tuple[Turn, ...]  # sorted by char_start, disjoint
    # (char_start, char_end, score, offset ms or -1) of the words below the confidence
    # threshold at write time.
    low_confidence: tuple[tuple[int, int, float, int], ...]
    confidence_available: bool
    # The transcript files the text was read from: more than 1 after a stop and start,
    # each file playing from 0:00; 1 for one recording; 0 for chat and Meet exports.
    recording_files: int = 0

    def slack_keyed(self) -> bool:
        """Whether a participant's store id is a Slack member id: a Slack thread or
        channel-day. An issue thread's store ids are its tracker's."""
        return self.kind == "chat" and self.item_type in SLACK_ITEM_TYPES

    def speaker_keys(self) -> tuple[str, ...]:
        """The distinct keys of every participant (name, email, in a Slack item the store
        id as a Slack id, and its `upstream_id`) and of every turn's label, sorted, an
        empty one dropped."""
        keys = {speaker_key("name", t.speaker) for t in self.turns}
        for p in self.participants:
            keys |= {
                speaker_key("name", p.name),
                speaker_key("email", p.email),
                speaker_key("uid", p.upstream_id),
            }
            if self.slack_keyed():
                keys.add(speaker_key("slack_id", p.store_id))
        keys.discard("")
        return tuple(sorted(keys))

    def overlapping(self, char_start: int, char_end: int) -> tuple[Turn, ...]:
        """The turns that share at least one char with `[char_start, char_end)`."""
        if char_end <= char_start:
            return ()
        first = bisect_right(self.turns, char_start, key=lambda t: t.char_end)
        found: list[Turn] = []
        for turn in self.turns[first:]:
            if turn.char_start >= char_end:
                break
            found.append(turn)
        return tuple(found)

    def emails(self) -> tuple[str, ...]:
        """The participants' distinct emails, sorted."""
        return tuple(sorted({p.email for p in self.participants if p.email}))

    def author_of(self, turn: Turn) -> tuple[str | None, bool | None]:
        """Who wrote `turn`, as an author rule reads it: their store id, and whether no
        person wrote it (a bot, app, integration, webhook or agent); None for what the map
        does not say (no store id, a turn written before its author kind was kept)."""
        ref = turn.speaker_ref
        who = self.participants[ref] if 0 <= ref < len(self.participants) else None
        bot: bool | None = turn.author_kind != "person" if turn.author_kind else None
        if who is not None and who.non_human:
            bot = True
        return (who.store_id or None) if who is not None else None, bot


def authors_of(turns: Sequence[Turn], cap: int) -> tuple[list[AuthorRef], int]:
    """One author per turn of `turns` (the cited passages, in order): its speaker, or
    `unknown` for a turn with none, when it was said and its link; the first `cap` of
    them, and how many there are."""
    authors = [
        AuthorRef(
            name=t.speaker or UNKNOWN_AUTHOR, at=clean_iso(t.said_at), permalink=t.permalink or None
        )
        for t in turns[:cap]
    ]
    return authors, len(turns)


@dataclass(frozen=True, slots=True)
class ItemMeta:
    """What a store's listing and per-item read say of one item before its text is
    fetched, and after the fetch what its text adds; the source rules judge an item by
    it."""

    item_id: str
    address: str
    item_type: str
    item_time: datetime | None
    title: str
    topic: str = ""
    first_line: str = ""  # a chat's first 200 characters of its first message; never stored
    participant_emails: tuple[str, ...] = ()
    participant_slack_ids: tuple[str, ...] = ()
    participant_names: tuple[str, ...] = ()
    # False only when the store has no participant data for this credential: none
    # readable, none kept, or a refusal other than 401 and 429. A read with no answer
    # raises instead, so the item waits.
    participants_known: bool = False
    meeting_id: str = ""
    starts_at: datetime | None = None
    channel_id: str = ""
    thread_ts: str = ""
    reactions: tuple[str, ...] = ()  # the first message's
    # True when only item-level rules and retention judge the item as a whole: a chat's
    # channel-day, whose participant and title rules apply per message. Never stored.
    item_rules_only: bool = False
    # What the field rules read; None where the item does not say. The upstream account
    # id of who started or wrote it, never stored in a document's metadata.
    author_id: str | None = None
    author_non_human: bool | None = None  # a bot, app, integration or webhook wrote it
    labels: tuple[str, ...] | None = None  # () when known to carry none
    # The channel, project, space, folder or repository id; a chat item's is its channel_id.
    container: str | None = None
    path: str | None = None  # from the container's root
    chars: int | None = None  # the length of the item's text, once it was read
    fetched: bool = False  # the text was read: a fetched item, or a stored copy


@dataclass(frozen=True, slots=True)
class DiscussionItem:
    meta: ItemMeta
    title: str
    text: str
    turn_map: TurnMap
    # The document's extra metadata: the store's `source_*` keys and conversion keys
    # (`text_sha256`); never a link, a topic, message text or a participant id.
    metadata: Mapping[str, Any]


class DiscussionSource(Protocol):
    """A store of meetings or chats a sync pass reads."""

    async def list_items(self, since: datetime | None) -> list[ItemMeta]: ...

    async def fetch(self, meta: ItemMeta) -> DiscussionItem: ...

    async def gone(self, address: str) -> bool | None:
        """True only on positive evidence the store deleted the item; False when it still
        has it; None when it cannot tell (401, 403, 429, 5xx, a timeout)."""
        ...


def discussion_kind(doc_metadata: Mapping[str, Any]) -> Kind | Literal[""]:
    """`meeting` for a transcript, `chat` for a Slack document, an issue thread or an email
    thread, else '': the one test of whether a document is a discussion."""
    if doc_metadata.get("ingested_format") == "transcript":
        return "meeting"
    if (
        doc_metadata.get("source_kind") == "slack"
        or doc_metadata.get(source_fields.ITEM_TYPE_KEY) in THREAD_ITEM_TYPES
    ):
        return "chat"
    return ""


_THREAD_TYPES_SQL = ", ".join(f"'{t}'" for t in THREAD_ITEM_TYPES)
# `discussion_kind` as a SQL condition on a stored document row's `metadata`.
DISCUSSION_DOC_SQL = (
    "(JSONExtractString(metadata, 'ingested_format') = 'transcript' "
    "OR JSONExtractString(metadata, 'source_kind') = 'slack' "
    f"OR JSONExtractString(metadata, 'source_item_type') IN ({_THREAD_TYPES_SQL}))"
)


def loom_titled(doc_metadata: Mapping[str, Any]) -> bool:
    """Whether Loom wrote the document's title: a Zoom transcript of a recording source,
    old or new, never notes by its title (`section_value.is_noise`). A Drive Meet export
    and a Slack document keep the title their store or source chose."""
    return (
        doc_metadata.get("source_kind") == "recording"
        and doc_metadata.get("ingested_format") == "transcript"
    )


def link_source_of(namespace: str, doc_metadata: Mapping[str, Any]) -> tuple[str, str] | None:
    """The `(namespace, source name)` whose `recording_links` switch gates the recording
    link of a document stored in `namespace`: a recording source's document, which is
    always of namespace access. None for any other document, whose link is served as
    stored. A recording document that names no source gates on a name no source has, so
    its link is never served."""
    if doc_metadata.get("source_kind") != "recording":
        return None
    name = doc_metadata.get("source_name")
    return namespace, name if isinstance(name, str) else ""


def normalize_name(value: str) -> str:
    """A person's name as Loom compares it: NFKC, case-folded, every run of whitespace one
    space, the ends trimmed."""
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def speaker_key(kind: SpeakerKeyKind, value: str) -> str:
    """`<kind>:<value>`, the value lower-cased (a name through `normalize_name`), an
    upstream id's `<source kind>:<id>` with the source kind lower-cased and the id as
    stored; '' when the value, or either part of an upstream id, is empty."""
    if kind == "name":
        v = normalize_name(value)
    elif kind in ("email", "slack_id"):
        v = value.strip().lower()
    elif kind == "uid":
        source, _, ident = value.partition(":")
        source, ident = source.strip().lower(), ident.strip()
        v = f"{source}:{ident}" if source and ident else ""
    else:
        raise ValueError(f"unknown speaker key kind {kind!r}")
    return f"{kind}:{v}" if v else ""


def section_map(
    *, kind: Kind, item_type: str, item_time: datetime | None, topic: str = ""
) -> TurnMap:
    """The map of a discussion document whose turns cannot be placed: it reads `section`
    and is never counted pending."""
    return TurnMap(kind, item_type, item_time, "section", None, "", topic, (), (), (), False)


def fit_blocks[T](
    fixed: Sequence[tuple[str, T | None]],
    blocks: Sequence[tuple[str, T]],
    omitted: Callable[[int], str],
    max_bytes: int,
) -> tuple[list[tuple[str, T | None]], int]:
    """A written thread's parts, which join with a blank line: `fixed`, then `blocks`,
    oldest first, each with who wrote it. Past `max_bytes` the fixed parts stay, the oldest
    blocks leave first and one line, `omitted(<count>)`, takes their place; no block is
    cut. Also answers how many blocks left."""
    parts = list(fixed)
    # Each block costs its text and the blank line before it. The line that counts the
    # blocks left out is paid for only when one is left out.
    costs = [len(text.encode()) + 2 for text, _ in blocks]
    room = max_bytes - len("\n\n".join(text for text, _ in parts).encode())
    cut = 0
    if costs and sum(costs) > room:
        room -= len(omitted(len(costs)).encode()) + 2
        while costs and room >= costs[-1]:
            room -= costs.pop()
        cut = len(costs)
        parts.append((omitted(cut), None))
    parts += blocks[cut:]
    return parts, cut


def block_spans[T](parts: Sequence[tuple[str, T | None]]) -> Iterator[tuple[int, int, T]]:
    """(start, end, who wrote it) of each part that has a writer, in the text the parts
    make joined with a blank line, in order; `end` is exclusive: a written thread's turns."""
    at = 0
    for text, by in parts:
        if by is not None:
            yield at, at + len(text), by
        at += len(text) + 2


def clock_text(ms: int) -> str:
    """`m:ss` under an hour, `h:mm:ss` from one hour."""
    whole = max(0, ms) // 1000
    hours, rest = divmod(whole, 3600)
    minutes, seconds = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{seconds:02d}" if hours else f"{minutes}:{seconds:02d}"


def offset_text(ms: int, precision: str, *, file: int = 1, files: int = 1) -> str:
    """Where a turn starts, as a person reads it: `12:34 into the recording`, `12:34 into
    the meeting` at a Meet export's time markers, or `0:05 into recording 2 of 2` for a
    meeting recorded in several files, where `ms` counts from that file's start."""
    if precision == "marker":
        return f"{clock_text(ms)} into the meeting"
    if files > 1 and file >= 1:
        return f"{clock_text(ms)} into recording {file} of {files}"
    return f"{clock_text(ms)} into the recording"


def speakers_of(labels: Iterable[str]) -> tuple[str, ...]:
    """The distinct non-empty speaker `labels` in the order they first speak, compared by
    `normalize_name`, each in its first spelling."""
    seen: dict[str, str] = {}
    for label in labels:
        key = normalize_name(label)
        if key and key not in seen:
            seen[key] = label
    return tuple(seen.values())


def strip_passcode(url: str) -> str:
    """`url` without a passcode or credential in its query or fragment; '' unless it is a
    link a reader may be shown (`source_fields.display_link`: https, a host, no user name
    or password before it)."""
    if source_fields.display_link(url) is None:
        return ""
    parts = urlsplit(url)
    query = urlencode(
        [
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if k.casefold() not in PASSCODE_PARAMS
        ]
    )
    held = parts.fragment.casefold()
    fragment = "" if any(f in held for f in _PASSCODE_FRAGMENTS) else parts.fragment
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, fragment))


@dataclass(frozen=True, slots=True)
class CitedSpan:
    """Text a read serves from a document, placed in the document's text, with what the
    read knows of the document: what a served chunk, passage or quote's `discussion` is
    built from."""

    namespace: str  # where the document is stored: a mirrored copy's mirror
    source_uri: str  # its stored address
    revision: int  # 0 when the chunk recorded none: no map matches
    doc_start: int  # the cited text's first char in the document's text; -1 when unknown
    doc_end: int  # exclusive
    narrow: tuple[int, int] | None  # a narrowed part of the cited text, in the document's text
    base: int  # served char ranges count from here: a hit's content, else the text's start
    limit: int | None  # served char ranges are clipped to [0, limit): a hit's content length
    kind: Kind | Literal[""] | None  # None: the document's metadata is not read yet
    title: str
    source_link: str | None  # the document's served link at its source
    item_time: datetime | None  # the document's source date
    # (namespace, source name) of the recording source whose switch gates the map's
    # recording link; None for any other document (an upload's link is served as stored).
    # No default: a span built without it would serve a link its switch turned off.
    link_source: tuple[str, str] | None
    # The transcriber of a machine transcript (`media.transcribed_by_of`); None for any
    # other document, or before its metadata is read.
    transcribed_by: TranscribedBy | None = None


# A word of a text: what the compared form keeps between two of its spaces.
_WORD = re.compile(r"\S+")


@dataclass(frozen=True, slots=True)
class RawIndex:
    """Where each word of a text stands in the text and in its compared form
    (`citations.compared_text`): a quote found in the compared form maps back to the
    text a turn map counts in."""

    words: tuple[tuple[int, int], ...]  # (start, end) of each word in the text
    starts: tuple[int, ...]  # each word's start in the compared form

    def span(self, canonical_start: int, canonical_len: int) -> tuple[int, int] | None:
        """The (start, end) in the text of the whole words that hold `canonical_len`
        chars of the compared form from `canonical_start`; None before the first word."""
        end = canonical_start + max(1, canonical_len) - 1
        first = bisect_right(self.starts, canonical_start) - 1
        last = bisect_right(self.starts, end) - 1
        if first < 0 or last < 0:
            return None
        return self.words[first][0], self.words[last][1]


def raw_index(text: str, canonical: str) -> RawIndex | None:
    """The index of `text`, whose compared form is `canonical`. None when the compared
    forms of its words, joined by one space, are not `canonical` (a form that composes
    across a word's edge): no turn is named rather than a wrong one."""
    words: list[tuple[int, int]] = []
    starts: list[int] = []
    forms: list[str] = []
    at = 0
    for m in _WORD.finditer(text):
        word = m.group()
        # ASCII is its own compared form; only the rest is normalized.
        form = word if word.isascii() else compared_text(word)
        if not form:
            continue
        words.append(m.span())
        starts.append(at)
        forms.append(form)
        at += len(form) + 1
    if " ".join(forms) != canonical:
        return None
    return RawIndex(tuple(words), tuple(starts))


def raw_span(text: str, canonical_start: int, canonical_len: int) -> tuple[int, int] | None:
    """Where in `text` the words stand that hold `canonical_len` chars of its compared
    form from `canonical_start`; None when its words cannot be placed (`raw_index`). For
    one quote: several quotes of one text share one `raw_index`."""
    index = raw_index(text, compared_text(text))
    return index.span(canonical_start, canonical_len) if index is not None else None


__all__ = [
    "AUTHOR_KINDS",
    "DISCUSSION_DOC_SQL",
    "DOCUMENT_MAX_BYTES",
    "ITEM_TYPES",
    "KINDS",
    "MAX_HIT_TURNS",
    "PASSCODE_PARAMS",
    "SLACK_ITEM_TYPES",
    "THREAD_ITEM_TYPES",
    "TIME_PRECISIONS",
    "TURNS_CURSOR_CHARS",
    "TURNS_PAGE",
    "UID_KINDS",
    "AuthorKind",
    "CitedSpan",
    "DiscussionItem",
    "DiscussionSource",
    "ItemMeta",
    "Kind",
    "Participant",
    "RawIndex",
    "SpeakerKeyKind",
    "TimePrecision",
    "Turn",
    "TurnMap",
    "authors_of",
    "block_spans",
    "clock_text",
    "discussion_kind",
    "fit_blocks",
    "link_source_of",
    "loom_titled",
    "normalize_name",
    "offset_text",
    "raw_index",
    "raw_span",
    "section_map",
    "speaker_key",
    "speakers_of",
    "strip_passcode",
]
