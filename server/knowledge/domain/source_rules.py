"""A served source's exclusion rules (docs/architecture/source-governance.md): parsing a
typed value into the keys the sync and governance compare, decoding a stored rule, and
matching a rule against what an item says of itself (`ItemMeta`). Pure: no I/O.

A rule keeps matching items out before they are fetched and deletes the stored items it
matches for good. A stored rule this build does not read is `RulesUnreadable`, never
"no rule": a reader taking it for none would fetch what an admin asked to keep out.

A participant key is exactly a `discussion_turns.speaker_keys` value, both built by
`discussion.speaker_key` with the one normalizer `discussion.normalize_name`; the `t:`,
`m:`, `o:`, `c:` and `a:` keys are the rules' own, and so are the field rules' `u:`, `l:`,
`k:`, `p:` and `n:` keys.

A field rule (FIELD_KINDS) compares one field an item carries, and is checked where its
source kind first carries the field (`stage_of`): before the fetch when the listing holds
it, else before the write, once the text is read (`Fetched`). An item that does not say
the field is never matched by the rule and stays.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, time, timedelta
from functools import lru_cache
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from server.core.errors import BadConfigError
from server.knowledge.domain import kinds, slack
from server.knowledge.domain.discussion import ItemMeta, normalize_name, speaker_key
from server.knowledge.domain.kinds.base import Stage
from server.knowledge.domain.source_controls import DISCUSSION_TYPES, kind_not_ready, utc_instant
from server.knowledge.domain.sources import meeting_id_of
from server.memory.domain.lineage import item_time_of, item_type_of

# The migration that creates the rules table; tests/unit/test_source_rules.py ties it to
# the file.
SOURCE_RULES_MIGRATION = 260
# The migration after which every live build reads the field rule kinds; the same test
# ties it to its file.
RULE_KINDS_MIGRATION = 295
MAX_RULES = 100  # not a setting: the set_rules op's wire contract, per source
MAX_RULE_CHANGES = 20  # not a setting: the wire contract, per list per call
NOTE_CHARS = 200  # not a setting: the wire contract
TITLE_MIN, TITLE_MAX = 3, 64  # not a setting: the wire contract
SAMPLE = 20  # not a setting: the wire contract, samples per rule in a preview
MATCHED_CHARS = 200  # not a setting: the matched text a sample quotes
# The rule kinds that compare one field an item carries.
FIELD_KINDS = ("author", "label", "container", "path_prefix", "min_length")
RULE_KINDS = (
    "title_contains",
    "participant",
    "meeting",
    "occurrence",
    "thread",
    "document",
    *FIELD_KINDS,
)
LABEL_MAX, ID_MAX, PATH_MAX = 100, 256, 1024  # not settings: the wire contract
MIN_LENGTH_MAX = 1_000_000  # not a setting: the wire contract
STORED_LABELS = 50  # not a setting: the labels a write records in a document's metadata
# Why a field rule is not decided yet: its field comes with the text, at write. Never
# counted unchecked.
AT_WRITE = "at_write"
BOT_AUTHOR = "u:*bot"  # an author rule's key for any bot, app, integration or webhook
# The metadata keys a write records for the field rules a stored copy is judged by.
CONTAINER_KEY, LABELS_KEY, PATH_KEY = "source_container", "source_labels", "source_path"
LABEL_TAG = "label:"  # a kind's tag that names one of an item's labels
# A source kind takes item rules once its turn feeds every listed item to the gate.
KINDS_OF: dict[str, frozenset[str]] = {
    "recording": frozenset({"title_contains", "participant", "meeting", "occurrence", "document"}),
    "gdrive": frozenset({"title_contains", "participant", "document"}),
    "notion": frozenset({"title_contains", "document"}),
    "linear": frozenset({"title_contains", "document"}),
    "slack": frozenset({"title_contains", "participant", "thread", "document"}),
}
# The fields of each kind's value; a participant takes exactly one identifier and a thread
# one of two forms.
_VALUE_KEYS = {
    "title_contains": ({"text"},),
    "participant": ({"email"}, {"slack_user_id"}, {"speaker_name"}),
    "meeting": ({"meeting_id"},),
    "occurrence": ({"meeting_id", "date", "timezone"},),
    "thread": ({"permalink"}, {"channel_id", "thread_ts"}),
    "document": ({"address"},),
    "author": ({"author_id"}, {"non_human"}),
    "label": ({"label"},),
    "container": ({"container_id"},),
    "path_prefix": ({"path"},),
    "min_length": ({"chars"},),
}
# The field rules each built-in source kind takes, and where its turn first carries each
# field: `listing` before the fetch, `fetch` before the write. A Slack listing holds a
# thread's starter and its channel; every kind's text, and so its length, comes with the
# fetch.
STAGE: Mapping[str, Mapping[str, Stage]] = {
    "slack": {"author": "listing", "container": "listing", "min_length": "fetch"},
    "recording": {"min_length": "fetch"},
    "gdrive": {"min_length": "fetch"},
    "notion": {"min_length": "fetch"},
    "linear": {"min_length": "fetch"},
}
# The field each field rule compares: an item that does not say it is unchecked,
# `no_<field>`. Each but `author` and `container` is the ItemMeta field of that name.
_FIELD = {
    "author": "author",
    "label": "labels",
    "container": "container",
    "path_prefix": "path",
    "min_length": "chars",
}
# The rule kinds that judge an item standing for several (a chat's channel-day) by its
# parts, never as a whole: who wrote a message, who took part, what it says and which
# message it is. Every other kind judges the item's own meta (`RuleSet.match`, and the
# preview's `source_rules._judge_parts`).
PART_KINDS = frozenset({"participant", "title_contains", "author", "thread"})
_IDENTIFIERS = {"email": "email", "slack_user_id": "slack_id", "speaker_name": "name"}
_MEETING_ID_RE = re.compile(r"\d{9,12}")  # the recording config's own rule (RECORDING_ID_RE)
_DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_TS_RE = re.compile(r"\d{10}\.\d{6}")  # a Slack ts, the typed {channel_id, thread_ts} form
_CHANNEL_RE = re.compile(r"C[A-Z0-9]{6,20}")  # public channels only, as parse_link refuses D…, G…
UNREADABLE_LABEL = "A rule Loom couldn't read"


class RulesUnreadable(ValueError):
    """A stored rule this build does not read, or a rules read that failed."""


def stage_of(source_kind: str) -> Mapping[str, Stage]:
    """The field rule kinds a source kind takes, each with where its turn checks it: what
    its native spec declares (`KindSpec.admission`), else STAGE."""
    found = kinds.spec(source_kind)
    if found is not None and found.admission:
        return found.admission
    return STAGE.get(source_kind, {})


def kinds_of(source_kind: str) -> frozenset[str]:
    """Every rule kind a source kind takes: its item rules and its field rules."""
    return KINDS_OF.get(source_kind, frozenset()).union(stage_of(source_kind))


def rule_number(rule_id: str) -> int:
    """The n of `r_<n>`; 0 for anything else."""
    tail = rule_id.removeprefix("r_")
    return int(tail) if tail.isdigit() and rule_id.startswith("r_") else 0


def asked_reason(kind: str, reason: str | None) -> str:
    """A `document` rule's reason, or privacy, its default, when none was sent or stored;
    '' for another kind, which carries no reason."""
    return (reason or "privacy") if kind == "document" else ""


@dataclass(frozen=True, slots=True)
class Rule:
    rule_id: str
    kind: str
    value: Mapping[str, str]
    match_keys: tuple[str, ...]
    note: str
    created_by: str
    created_at: datetime
    # A `document` rule's: why it removed the document for good (REASONS) and who asked,
    # an email address or a principal; '' on other kinds.
    reason: str = ""
    requester: str = ""

    def label(self) -> str:
        """The rule in words, as the dashboard and the CLI list it."""
        v = self.value
        if self.kind == "title_contains":
            return f"Title contains '{v.get('text', '')}'"
        if self.kind == "participant":
            return f"Attended by {next(iter(v.values()), '')}"
        if self.kind == "meeting":
            return f"Meeting {v.get('meeting_id', '')}"
        if self.kind == "occurrence":
            meeting, day, zone = v.get("meeting_id", ""), v.get("date", ""), v.get("timezone", "")
            return f"Meeting {meeting} on {day} ({zone})"
        if self.kind == "thread":
            return f"Thread {v.get('channel_id', '')} {v.get('thread_ts', '')}"
        if self.kind == "author":
            if "non_human" in v:
                return "Written by a bot or integration"
            return f"Written by {v.get('author_id', '')}"
        if self.kind == "label":
            return f"Labelled '{v.get('label', '')}'"
        if self.kind == "container":
            return f"In {v.get('container_id', '')}"
        if self.kind == "path_prefix":
            return f"Under {v.get('path', '')}"
        if self.kind == "min_length":
            return f"Shorter than {v.get('chars', '')} characters"
        return "One document"


@dataclass(frozen=True, slots=True)
class Matched:
    # topic | title | first_line | participant | meeting_id | starts_at | thread | address
    # | author | label | container | path | length
    field: str
    text: str  # the matched field's value, at most MATCHED_CHARS characters


@dataclass(frozen=True, slots=True)
class RuleSet:
    rules: tuple[Rule, ...]
    # (rule_id, version) of every row read: what an op planned on
    versions: tuple[tuple[str, int], ...] = ()
    kind: str = ""  # the source kind: which field a title rule reads

    def excludes(self, meta: ItemMeta) -> str | None:
        """The first rule (by number) that matches `meta`, or None."""
        return next((r.rule_id for r in self.rules if self.match(r, meta) is not None), None)

    def active(self, rule_id: str) -> bool:
        return any(r.rule_id == rule_id for r in self.rules)

    def unchecked(self, meta: ItemMeta) -> tuple[str, ...]:
        """The rules that cannot be decided on `meta`: it is written, and counted. A rule
        decided at write is not one of them before the fetch (`AT_WRITE`)."""
        found = ((r.rule_id, self.why_unchecked(r, meta)) for r in self.rules)
        return tuple(rule_id for rule_id, why in found if why and why != AT_WRITE)

    def at_write(self, rule: Rule) -> bool:
        """Whether `rule` is decided before the write: its field comes with the text."""
        return stage_of(self.kind).get(rule.kind) == "fetch"

    def why_unchecked(self, rule: Rule, meta: ItemMeta) -> str:
        """'' when `rule` can be decided on `meta`, else why not: a participant rule on a
        meeting or chat item with no participant data (`no_participant_data`) or none of
        the rule's identifier type (`no_participant_emails`, `no_slack_ids`); a recording's
        title rule on an item with no topic (`no_topic`); a field rule on an item that does
        not say its field (`no_author`, `no_labels`, `no_container`, `no_path`,
        `no_chars`), or before the fetch when it is decided at write (`AT_WRITE`). A whole
        channel-day is judged by its parts for PART_KINDS, so '' for an `item_rules_only`
        meta."""
        if meta.item_rules_only and rule.kind in PART_KINDS:
            return ""
        if rule.kind in FIELD_KINDS:
            if not meta.fetched and self.at_write(rule):
                return AT_WRITE
            return "" if _value(rule, meta) is not None else f"no_{_FIELD[rule.kind]}"
        if rule.kind == "title_contains":
            return "no_topic" if self.kind == "recording" and not meta.topic else ""
        if rule.kind != "participant" or meta.item_type not in DISCUSSION_TYPES:
            return ""
        if not meta.participants_known:
            return "no_participant_data"
        prefix = rule.match_keys[0].split(":", 1)[0]
        if prefix == "email" and not meta.participant_emails:
            return "no_participant_emails"
        if prefix == "slack_id" and not meta.participant_slack_ids:
            return "no_slack_ids"
        return ""

    def match(self, rule: Rule, meta: ItemMeta) -> Matched | None:
        """What of `meta` the rule matches, or None. A recording's title rule reads the
        meeting's topic alone: its title is Loom's `Meeting <id> <time>`, which would match
        by date, time or id. An `item_rules_only` meta is matched by no rule of
        PART_KINDS."""
        if meta.item_rules_only and rule.kind in PART_KINDS:
            return None
        key = rule.match_keys[0]
        if rule.kind in FIELD_KINDS:
            return _field(rule, meta)
        if rule.kind == "title_contains":
            field = _TITLE_FIELDS.get(self.kind, "title")
            text = getattr(meta, field)
            if text and key[2:] in normalize_name(text):
                return Matched(field, text[:MATCHED_CHARS])
            return None
        if rule.kind == "participant":
            return _participant(key, meta)
        if rule.kind == "meeting":
            return Matched("meeting_id", meta.meeting_id) if meta.meeting_id == key[2:] else None
        if rule.kind == "occurrence":
            return _occurrence(rule.value, meta)
        if rule.kind == "thread":
            _, channel, ts = key.split(":", 2)
            if meta.channel_id.lower() == channel and meta.thread_ts == ts:
                return Matched("thread", f"{meta.channel_id} {ts}")
            return None
        return Matched("address", meta.address[:MATCHED_CHARS]) if meta.address == key[2:] else None


_TITLE_FIELDS = {"recording": "topic", "slack": "first_line"}
_PARTICIPANT_FIELDS = {
    "email": "participant_emails",
    "slack_id": "participant_slack_ids",
    "name": "participant_names",
}


def container_of(meta: ItemMeta) -> str | None:
    """Where an item lives, as a container rule compares it: a chat item's channel."""
    return meta.container if meta.container is not None else (meta.channel_id or None)


def norm_path(path: str) -> str:
    """A path as a path rule compares it: one leading `/`, no trailing one, each run of
    `/` one."""
    return "/" + "/".join(part for part in path.split("/") if part)


def _value(rule: Rule, meta: ItemMeta) -> Any:
    """The field of `meta` a field rule compares (`_FIELD`); None when `meta` does not say
    it. A bot author rule reads whether no person wrote the item."""
    if rule.kind == "author":
        return meta.author_non_human if rule.match_keys[0] == BOT_AUTHOR else meta.author_id
    if rule.kind == "container":
        return container_of(meta)
    return getattr(meta, _FIELD[rule.kind])


def _field(rule: Rule, meta: ItemMeta) -> Matched | None:
    """What of `meta` a field rule matches, or None."""
    value, key = _value(rule, meta), rule.match_keys[0]
    if value is None:
        return None
    if key == BOT_AUTHOR:
        return Matched("author", (meta.author_id or "bot")[:MATCHED_CHARS]) if value else None
    if rule.kind == "author":
        return Matched("author", value[:MATCHED_CHARS]) if value.lower() == key[2:] else None
    if rule.kind == "label":
        label = next((x for x in value if normalize_name(x) == key[2:]), None)
        return Matched("label", label[:MATCHED_CHARS]) if label is not None else None
    if rule.kind == "container":
        return Matched("container", value[:MATCHED_CHARS]) if value == key[2:] else None
    if rule.kind == "path_prefix":
        path, prefix = norm_path(value), key[2:]
        if prefix == "/" or path == prefix or path.startswith(prefix + "/"):
            return Matched("path", path[:MATCHED_CHARS])
        return None
    return Matched("length", str(value)) if value < int(key[2:]) else None


def _participant(key: str, meta: ItemMeta) -> Matched | None:
    kind = key.split(":", 1)[0]
    values: Iterable[str] = getattr(meta, _PARTICIPANT_FIELDS[kind])
    found = next((v for v in values if speaker_key(kind, v) == key), None)  # type: ignore[arg-type]
    return Matched("participant", found[:MATCHED_CHARS]) if found is not None else None


def _occurrence(value: Mapping[str, str], meta: ItemMeta) -> Matched | None:
    if meta.meeting_id != value.get("meeting_id") or meta.starts_at is None:
        return None
    start, end = occurrence_window(value.get("date", ""), value.get("timezone", ""))
    if start <= meta.starts_at.astimezone(UTC) < end:
        return Matched("starts_at", _z(meta.starts_at))
    return None


def _z(at: datetime) -> str:
    return at.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


@lru_cache(maxsize=256)
def occurrence_window(day: str, timezone: str) -> tuple[datetime, datetime]:
    """The UTC window [00:00 local, the next 00:00 local) of `day` in `timezone`: 23, 24
    or 25 hours across a daylight-saving change."""
    zone = ZoneInfo(timezone)
    d = date.fromisoformat(day)
    start = datetime.combine(d, time(0), tzinfo=zone)
    end = datetime.combine(d + timedelta(days=1), time(0), tzinfo=zone)
    return start.astimezone(UTC), end.astimezone(UTC)


def _refuse(message: str, reason: str) -> BadConfigError:
    return BadConfigError(message, reason=reason)


def _fields(kind: str, value: Mapping[str, str]) -> dict[str, str]:
    """The value trimmed, refused unless it is one of the kind's forms with no empty field."""
    if not isinstance(value, Mapping) or not all(
        isinstance(k, str) and isinstance(v, str) for k, v in value.items()
    ):
        raise _refuse("A rule's value is an object of strings.", "value")
    trimmed = {k: v.strip() for k, v in value.items()}
    if kind == "occurrence" and set(trimmed) == {"meeting_id", "date"}:
        raise _refuse(
            "Name the meeting's time zone, for example Europe/Berlin.", "timezone_required"
        )
    if set(trimmed) not in _VALUE_KEYS[kind] or not all(trimmed.values()):
        forms = " or ".join(
            "{" + ", ".join(sorted(f)) + "}" for f in sorted(_VALUE_KEYS[kind], key=sorted)
        )
        article = "An" if kind[0] in "aeiou" else "A"
        raise _refuse(f"{article} {kind} rule takes {forms}, each not empty.", "value")
    return trimmed


def parse_rule(
    source_kind: str, kind: str, value: Mapping[str, str], note: str
) -> tuple[str, dict[str, str], tuple[str, ...]]:
    """(kind, the value as stored, its match keys); BadConfigError with `detail.reason`."""
    taken = kinds_of(source_kind)
    if not taken:
        raise kind_not_ready(source_kind)
    if kind not in RULE_KINDS or kind not in taken:
        raise _refuse(f"A {source_kind} source takes no {kind} rule.", "rule_kind")
    if len(note) > NOTE_CHARS:
        raise _refuse(f"A rule's note takes at most {NOTE_CHARS} characters.", "note_long")
    v = _fields(kind, value)
    if kind in FIELD_KINDS:
        stored, key = _field_rule(kind, v)
        return kind, stored, (key,)
    if kind == "title_contains":
        text = v["text"]
        if len(text) < TITLE_MIN:
            raise _refuse("A title rule needs 3 to 64 characters.", "title_short")
        if len(text) > TITLE_MAX:
            raise _refuse("A title rule needs 3 to 64 characters.", "title_long")
        return kind, v, ("t:" + normalize_name(text),)
    if kind == "participant":
        ((field, ident),) = v.items()
        if field == "email" and "@" not in ident:
            raise _refuse("An email rule needs an email address.", "value")
        return kind, v, (speaker_key(_IDENTIFIERS[field], ident),)  # type: ignore[arg-type]
    if kind in ("meeting", "occurrence"):
        meeting = "".join(v["meeting_id"].split())
        if not _MEETING_ID_RE.fullmatch(meeting):
            raise _refuse("A meeting ID is the 9 to 12 digits of the Zoom invite.", "meeting_id")
        if kind == "meeting":
            return kind, {"meeting_id": meeting}, ("m:" + meeting,)
        start, end = _window(v["date"], v["timezone"])
        stored = {"meeting_id": meeting, "date": v["date"], "timezone": v["timezone"]}
        return kind, stored, (f"o:{meeting}:{_z(start)}:{_z(end)}",)
    if kind == "thread":
        stored = thread_value(v)
        return kind, stored, (f"c:{stored['channel_id'].lower()}:{stored['thread_ts']}",)
    return kind, v, ("a:" + v["address"],)


def _field_rule(kind: str, v: dict[str, str]) -> tuple[dict[str, str], str]:
    """A field rule's value as stored and its match key."""
    if kind == "author":
        if "non_human" in v:
            if v["non_human"] != "true":
                raise _refuse('A bot author rule takes {"non_human": "true"}.', "value")
            return v, BOT_AUTHOR
        author = v["author_id"]
        if len(author) > ID_MAX or author.startswith("*") or len(author.split()) > 1:
            raise _refuse(
                f"An author rule takes an upstream account id: 1 to {ID_MAX} characters, "
                "with no space.",
                "value",
            )
        return v, "u:" + author.lower()
    if kind == "label":
        if len(v["label"]) > LABEL_MAX:
            raise _refuse(f"A label rule takes 1 to {LABEL_MAX} characters.", "label_long")
        return v, "l:" + normalize_name(v["label"])
    if kind == "container":
        if len(v["container_id"]) > ID_MAX:
            raise _refuse(
                f"A container rule takes the container's id: 1 to {ID_MAX} characters.", "value"
            )
        return v, "k:" + v["container_id"]
    if kind == "path_prefix":
        path = norm_path(v["path"])  # bounded as stored, as `recorded_fields` cuts a path
        if len(path) > PATH_MAX:
            raise _refuse(f"A path rule takes 1 to {PATH_MAX:,} characters.", "path_long")
        return {"path": path}, "p:" + path
    chars = v["chars"]
    if not (chars.isascii() and chars.isdigit() and 1 <= int(chars) <= MIN_LENGTH_MAX):
        raise _refuse(f"A length rule takes 1 to {MIN_LENGTH_MAX:,} characters.", "min_length")
    return {"chars": str(int(chars))}, f"n:{int(chars)}"


def _window(day: str, timezone: str) -> tuple[datetime, datetime]:
    if not _DATE_RE.fullmatch(day):
        raise _refuse("An occurrence's date reads YYYY-MM-DD.", "date")
    try:
        date.fromisoformat(day)
    except ValueError:
        raise _refuse("An occurrence's date reads YYYY-MM-DD.", "date") from None
    try:
        return occurrence_window(day, timezone)
    except (ZoneInfoNotFoundError, ValueError):
        raise _refuse(
            f"{timezone!r} is no time zone Loom knows; name one such as Europe/Berlin.",
            "timezone",
        ) from None


def thread_value(value: Mapping[str, str]) -> dict[str, str]:
    """A thread as stored, {channel_id, thread_ts}: from a permalink (a reply's names its
    thread through `thread_ts`), or from the typed form."""
    if "permalink" in value:
        link = slack.parse_link(value["permalink"])
        if isinstance(link, str) or not link.ts:
            why = link if isinstance(link, str) else "it names no message"
            raise _refuse(f"Not a Slack thread link: {why}.", "permalink")
        return {"channel_id": link.channel_id, "thread_ts": link.thread_ts or link.ts}
    channel, ts = value["channel_id"].upper(), value["thread_ts"]
    if not _CHANNEL_RE.fullmatch(channel) or not _TS_RE.fullmatch(ts):
        raise _refuse("A thread is a public channel id (C…) and a message ts.", "value")
    return {"channel_id": channel, "thread_ts": ts}


def canonical(kind: str, value: Mapping[str, str]) -> dict[str, Any]:
    """An added rule as the preview hash carries it."""
    return {"kind": kind, "value": dict(sorted(value.items()))}


def _same_keys(kind: str, stored: tuple[str, ...], parsed: tuple[str, ...]) -> bool:
    """Whether `stored` are the keys `parse_rule` writes for the value. An occurrence key's
    UTC window comes from the time-zone database, which an update or another build's copy
    can move, so only its meeting id is compared: the match computes the window from the
    value, and a rule never turns unreadable over data derived from it."""
    if kind != "occurrence":
        return stored == parsed
    return len(stored) == 1 and stored[0].split(":", 2)[:2] == parsed[0].split(":", 2)[:2]


def decode_rule(row: Mapping[str, Any], *, source_kind: str) -> Rule:
    """One active rule row, its keys as this build parses its value; RulesUnreadable for
    a kind this build does not read, a value that is no JSON object of strings, or keys
    `parse_rule` would not write (an occurrence's window aside, `_same_keys`)."""
    try:
        kind, note = str(row["kind"]), str(row.get("note") or "")
        raw = row["value"]
        value = json.loads(raw) if isinstance(raw, str | bytes) else raw
        keys = tuple(str(k) for k in row["match_keys"])
        created_at = row["created_at"]
    except (KeyError, TypeError, ValueError):
        raise RulesUnreadable("a column is missing or not its type") from None
    if not isinstance(created_at, datetime):
        raise RulesUnreadable("created_at is not a time")
    try:
        parsed_kind, stored, expected = parse_rule(source_kind, kind, value, note)
    except BadConfigError as e:
        raise RulesUnreadable(f"the rule does not parse: {e.extra.get('reason', '')}") from None
    if not _same_keys(parsed_kind, keys, expected) or stored != value:
        raise RulesUnreadable("the stored keys are not the value's")
    return Rule(
        rule_id=str(row["rule_id"]),
        kind=parsed_kind,
        value=stored,
        match_keys=expected,
        note=note,
        created_by=str(row.get("created_by") or ""),
        created_at=utc_instant(created_at),
        reason=str(row.get("reason") or ""),
        requester=str(row.get("requester") or ""),
    )


@dataclass(frozen=True, slots=True)
class TurnHeader:
    """A stored document's newest turn-map row, its header columns only."""

    topic: str
    participant_emails: tuple[str, ...]
    speaker_keys: tuple[str, ...]  # discussion.speaker_key values


def _keyed(keys: Iterable[str], prefix: str) -> tuple[str, ...]:
    return tuple(k.removeprefix(prefix) for k in keys if k.startswith(prefix))


def default_stored_item_meta(
    *, uri: str, title: str, metadata: Mapping[str, Any], header: TurnHeader | None
) -> ItemMeta:
    """A stored document as its rules read it, for a kind with no builder of its own: the
    topic and participants from its turn-map header alone (never from metadata), a
    recording's meeting id from its metadata or its pre-meeting-id title."""
    keys = header.speaker_keys if header is not None else ()
    when = item_time_of(metadata)
    transcript = metadata.get("ingested_format") == "transcript"
    return ItemMeta(
        item_id=str(metadata.get("ingested_from") or ""),
        address=uri,
        item_type=item_type_of(metadata),
        item_time=when,
        title=title,
        topic=header.topic if header is not None else "",
        participant_emails=tuple(
            dict.fromkeys([*(header.participant_emails if header else ()), *_keyed(keys, "email:")])
        ),
        participant_slack_ids=_keyed(keys, "slack_id:"),
        participant_names=_keyed(keys, "name:"),
        participants_known=bool(keys),
        meeting_id=meeting_id_of(metadata, title),
        starts_at=when if transcript else None,
    )


def labels_of(kind_tags: Iterable[str]) -> tuple[str, ...]:
    """The labels a kind's `label:<name>` tags name, in order, each once."""
    found = (t[len(LABEL_TAG) :].strip() for t in kind_tags if t.startswith(LABEL_TAG))
    return tuple(dict.fromkeys(label for label in found if label))


@dataclass(frozen=True, slots=True)
class Fetched:
    """What an item's fetch adds to what its listing said of it: its text's length and
    its labels (None when its kind carries none). Who started it is the item's own meta's
    to say (a chat thread's, from its parent message), never its turn map's first turn,
    which retention's cut or a speaker's suppression may have left out."""

    chars: int
    labels: tuple[str, ...] | None = None

    @classmethod
    def of(cls, source_kind: str, text: str, kind_tags: Iterable[str]) -> Fetched:
        labels = labels_of(kind_tags) if "label" in stage_of(source_kind) else None
        return cls(len(text), labels)

    def onto(self, meta: ItemMeta) -> ItemMeta:
        """`meta` read: fetched, its length set, and its labels where `meta` does not say
        them."""
        labels = meta.labels if meta.labels is not None else self.labels
        return replace(meta, fetched=True, chars=self.chars, labels=labels)


def recorded_fields(meta: ItemMeta) -> dict[str, Any]:
    """The metadata keys a write records for the field rules its stored copy is judged by:
    its container, labels (at most STORED_LABELS; [] when known to be none) and path,
    each only when known. Never its author: author rules read a stored copy's turn map.
    A container or label longer than a rule may name (ID_MAX, LABEL_MAX) is left out
    rather than cut: a cut one could match a rule the whole one does not, and the whole
    one matches no rule. A path past PATH_MAX is cut to its deepest folder within it,
    which the path rules that match the whole path match, and no other."""
    out: dict[str, Any] = {}
    if meta.container is not None and len(meta.container) <= ID_MAX:
        out[CONTAINER_KEY] = meta.container
    if meta.labels is not None:
        labels = [label for label in meta.labels if len(label) <= LABEL_MAX]
        out[LABELS_KEY] = labels[:STORED_LABELS]
    if meta.path is not None:
        path = norm_path(meta.path)
        if len(path) > PATH_MAX:
            path = path[: path.rfind("/", 0, PATH_MAX + 1)] or "/"
        out[PATH_KEY] = path
    return out


def stored_meta(meta: ItemMeta, metadata: Mapping[str, Any], *, chars: int | None) -> ItemMeta:
    """A stored copy's `meta` with what its write recorded for the field rules
    (`recorded_fields`, each None when not recorded) and its text's length when the read
    took it (`chars`): a copy is a fetched item."""
    container, path = metadata.get(CONTAINER_KEY), metadata.get(PATH_KEY)
    labels = metadata.get(LABELS_KEY)
    return replace(
        meta,
        container=meta.container if meta.container is not None else _text(container),
        labels=meta.labels if meta.labels is not None else _texts(labels),
        path=meta.path if meta.path is not None else _text(path),
        chars=chars,
        fetched=True,
    )


def _text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _texts(value: object) -> tuple[str, ...] | None:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return None
    return tuple(value)


__all__ = [
    "AT_WRITE",
    "BOT_AUTHOR",
    "FIELD_KINDS",
    "ID_MAX",
    "KINDS_OF",
    "LABEL_MAX",
    "MATCHED_CHARS",
    "MAX_RULES",
    "MAX_RULE_CHANGES",
    "MIN_LENGTH_MAX",
    "NOTE_CHARS",
    "PART_KINDS",
    "PATH_MAX",
    "RULE_KINDS",
    "RULE_KINDS_MIGRATION",
    "SAMPLE",
    "SOURCE_RULES_MIGRATION",
    "STAGE",
    "TITLE_MAX",
    "TITLE_MIN",
    "UNREADABLE_LABEL",
    "Fetched",
    "Matched",
    "Rule",
    "RuleSet",
    "RulesUnreadable",
    "TurnHeader",
    "asked_reason",
    "canonical",
    "container_of",
    "decode_rule",
    "default_stored_item_meta",
    "kinds_of",
    "labels_of",
    "norm_path",
    "occurrence_window",
    "parse_rule",
    "recorded_fields",
    "rule_number",
    "stage_of",
    "stored_meta",
    "thread_value",
]
