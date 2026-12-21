"""A namespace's attribution opt-out list: the people whose meeting maps read them as
`Participant`, their name and email out of the participants and speaker keys, their
words kept (docs/features/namespaces-and-sharing.md, Attribution opt-out).

The list is stored on the namespace's registry row as JSON (`encode`, `decode`): per
person the keyed hash of their email and of each display name given with it
(`person_hash`), a masked hint an admin recognizes them by, and who added them when.
No address is held in clear. Pure: no I/O.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from server.core.hashing import sha256_value
from server.erasure.domain.person_hash import name_tokens, person_hash, strong_tokens
from server.erasure.domain.speaker_match import HashedPerson, match_turn_map
from server.knowledge.domain import speaker_text
from server.knowledge.domain.discussion import DiscussionItem

COLUMN = "attribution_opt_out"  # the registry column that stores the list
MAX_ENTRIES = 1_000  # not a setting: the field's bound
MAX_CHANGES = 50  # not a setting: people added or removed per list per call
MAX_NAMES = 4  # not a setting: display names an entry keeps
EMAIL_MAX_CHARS = 254  # not a setting: the longest address a mailbox takes
# The kinds whose sync gate reads the list before a turn: they write meeting maps.
MEETING_MAP_KINDS = frozenset({"recording", "gdrive"})
_HASH = re.compile(r"[0-9a-f]{64}")
_NAMED = re.compile(r"(?P<name>[^<>]*)<(?P<email>[^<>]*)>")  # `Name <email>`
_ADDRESS = re.compile(r"[^\s@<>\"]+@[^\s@<>\"]+")
_MASK = "•••"


@dataclass(frozen=True, slots=True)
class OptOutEntry:
    sha256: str  # person_hash(org, "email", email)
    name_sha256: tuple[str, ...]  # person_hash(org, "name", n) of each display name
    hint: str  # the address masked, "a•••@example.com"
    added_by: str  # the admin who added the person; '' once a user erasure blanked it
    added_at: datetime  # aware UTC

    def as_json(self) -> dict[str, Any]:
        return {
            "sha256": self.sha256,
            "name_sha256": list(self.name_sha256),
            "hint": self.hint,
            "added_by": self.added_by,
            "added_at": self.added_at.astimezone(UTC).isoformat(timespec="milliseconds"),
        }


@dataclass(frozen=True, slots=True)
class OptOut:
    org: str
    entries: tuple[OptOutEntry, ...]

    def empty(self) -> bool:
        return not self.entries

    def person(self) -> HashedPerson:
        """Every entry's hashes as one person, as the speaker matcher reads them."""
        return HashedPerson(
            self.org,
            frozenset(e.sha256 for e in self.entries),
            frozenset(),
            frozenset(h for e in self.entries for h in e.name_sha256),
        )

    def covers(self, name: str, email: str) -> bool:
        """Whether the list holds the person a speaker key names: by their email, or by a
        display name alone when there is no email. A blank value matches nothing."""
        if email.strip():
            return _hashed(self.org, "email", email) in {e.sha256 for e in self.entries}
        return _hashed(self.org, "name", name) in {h for e in self.entries for h in e.name_sha256}


def _hashed(org: str, kind: str, value: str) -> str:
    try:
        return person_hash(org, kind, value)  # type: ignore[arg-type]
    except ValueError:
        return ""


def parse_person(raw: str) -> tuple[str, tuple[str, ...]]:
    """`ana@example.com` or `Ana Ruiz <ana@example.com>` -> (the email lower-cased, the
    display names). ValueError for text with no address, an address over
    EMAIL_MAX_CHARS, or a display name too short to tell people apart."""
    named = _NAMED.fullmatch(raw.strip())
    name, email = (named["name"], named["email"]) if named else ("", raw.strip())
    email = email.strip().lower()
    local, at, domain = email.partition("@")
    if not (local and at and domain and _ADDRESS.fullmatch(email)) or len(email) > EMAIL_MAX_CHARS:
        raise ValueError("Write a person as an email, or as Name <email>.")
    name = " ".join(name.strip().strip('"').split())
    if name and not strong_tokens(name_tokens(name)):
        raise ValueError("Write a person as an email, or as Name <email>.")
    return email, ((name,) if name else ())


def hint_of(email: str) -> str:
    """The address an admin recognizes an entry by: its first character, a mask and its
    domain."""
    local, _, domain = email.partition("@")
    return f"{local[:1]}{_MASK}@{domain}"


def entry_of(org: str, raw: str, *, actor: str, at: datetime) -> OptOutEntry:
    """The entry `raw` (`parse_person`) adds, added by `actor` at `at`. ValueError."""
    email, names = parse_person(raw)
    return OptOutEntry(
        sha256=person_hash(org, "email", email),
        name_sha256=tuple(sorted({person_hash(org, "name", n) for n in names})),
        hint=hint_of(email),
        added_by=actor,
        added_at=at,
    )


def changed_list(
    current: Sequence[OptOutEntry], add: Sequence[OptOutEntry], remove: Iterable[str]
) -> tuple[OptOutEntry, ...]:
    """`current` without the entries of the hashes in `remove`, with `add`: an added
    person already listed keeps when and by whom they were added and gains the new
    display names, up to MAX_NAMES. In the order they were added."""
    gone = set(remove)
    kept = {e.sha256: e for e in current if e.sha256 not in gone}
    for e in add:
        held = kept.get(e.sha256)
        if held is None:
            kept[e.sha256] = e
            continue
        names = (*held.name_sha256, *(h for h in e.name_sha256 if h not in held.name_sha256))
        kept[e.sha256] = replace(held, name_sha256=names[:MAX_NAMES])
    return tuple(sorted(kept.values(), key=lambda e: e.added_at))


def attribution_hash(
    org: str,
    namespace: str,
    add: Sequence[OptOutEntry],
    remove: Sequence[str],
    maps: Sequence[tuple[str, int]],
) -> str:
    """The attribution part of a settings call's `preview_sha256`: the people added and
    removed and the meeting maps, by address and revision, the change rewrites. Order
    free; never answered alone."""
    return sha256_value(
        {
            "v": 1,
            "org": org,
            "ns": namespace,
            "add": sorted([e.sha256, sorted(e.name_sha256)] for e in add),
            "remove": sorted(remove),
            "maps": sorted([u, r] for u, r in maps),
        }
    )


def encode(entries: Sequence[OptOutEntry]) -> str:
    """The registry column's value: `[]` for none."""
    return json.dumps([e.as_json() for e in entries], sort_keys=True, separators=(",", ":"))


def decode(raw: object) -> tuple[OptOutEntry, ...]:
    """The entries the registry column holds; '' or none reads as the empty list.
    ValueError for a value this build does not read: text that is not a list of
    entries, a hash that is not 64 hex characters, or more than MAX_ENTRIES."""
    if raw is None or raw == "":
        return ()
    if not isinstance(raw, str):
        raise ValueError("the opt-out list is not text")
    try:
        found = json.loads(raw)
    except json.JSONDecodeError as e:
        raise ValueError("the opt-out list is not JSON") from e
    if not isinstance(found, list) or len(found) > MAX_ENTRIES:
        raise ValueError("the opt-out list is not a list within its bound")
    return tuple(_entry(e) for e in found)


def _entry(value: object) -> OptOutEntry:
    if not isinstance(value, dict):
        raise ValueError("an opt-out entry is not an object")
    sha, names = value.get("sha256"), value.get("name_sha256")
    hint, by, at = value.get("hint"), value.get("added_by"), value.get("added_at")
    if not (isinstance(sha, str) and _HASH.fullmatch(sha)):
        raise ValueError("an opt-out entry's hash is not 64 hex characters")
    if not isinstance(names, list) or not all(
        isinstance(h, str) and _HASH.fullmatch(h) for h in names
    ):
        raise ValueError("an opt-out entry's name hashes are not 64 hex characters each")
    if not (isinstance(hint, str) and isinstance(by, str) and isinstance(at, str)):
        raise ValueError("an opt-out entry lacks its hint, adder or time")
    when = datetime.fromisoformat(at)
    return OptOutEntry(
        sha, tuple(names), hint, by, when if when.tzinfo else when.replace(tzinfo=UTC)
    )


def forget_adder(
    raw: object, forms: frozenset[str], through: datetime | None = None
) -> tuple[str, int]:
    """The stored list `raw` with `added_by` blanked on each entry whose adder is one of
    `forms` (case-folded principals), and how many were. With `through` (a whole second,
    aware UTC) an entry added in a later second is left as it is. ValueError as `decode`."""
    entries = decode(raw)
    end = through and through + timedelta(seconds=1)

    def named(e: OptOutEntry) -> bool:
        return e.added_by.casefold() in forms and (end is None or e.added_at < end)

    kept = [replace(e, added_by="") if named(e) else e for e in entries]
    return encode(kept), sum(1 for e in entries if e.added_by and named(e))


def relabel(item: DiscussionItem, optout: OptOut) -> tuple[DiscussionItem, int]:
    """`item` with the listed people's turns read as `Participant` and their
    participant entries removed, and how many turns now read it. A chat, an empty list
    and a map that names none of them come back as the same object."""
    if optout.empty() or item.turn_map.kind != "meeting":
        return item, 0
    m = match_turn_map(optout.person(), item.turn_map, item.text, selected=None)
    if not m.turn_ids and not m.participants:
        return item, 0
    r = speaker_text.relabel_turns(
        item.text, item.turn_map, item.title, turn_ids=m.turn_ids, participants=m.participants
    )
    if (r.text, r.turn_map) == (item.text, item.turn_map):
        return item, 0
    return replace(item, text=r.text, turn_map=r.turn_map), r.turns_removed


__all__ = [
    "COLUMN",
    "MAX_CHANGES",
    "MAX_ENTRIES",
    "MAX_NAMES",
    "MEETING_MAP_KINDS",
    "OptOut",
    "OptOutEntry",
    "attribution_hash",
    "changed_list",
    "decode",
    "encode",
    "entry_of",
    "forget_adder",
    "hint_of",
    "parse_person",
    "relabel",
]
