"""The order `knowledge.catalog` serves its entries in, how one page takes them under the
reply budget, and the cursor a cut page continues by (docs/features/knowledge.md,
Catalogue). Pure: no I/O.

An answer is a list of entries in six phases, in this order: the cards (sources, then
registrations, then repository sets), the channels waiting for their notice, the
described items, the other items, the summary lines and the pushed sets. Inside a phase
the entries sort by their phase's key (`card_sort_key` and the others), which holds only
what the stats generation a chain reads pins (a count, a time), never what is judged at
read (an age) or edited on a card, so every page of one chain sorts alike. A page takes the
entries in that order while they fit, and stops at the first that does not: an entry is
never skipped for a smaller one after it, so following the cursor to the end serves
every entry once, in order. An item or a waiting channel whose card the page does not
serve carries its card's header, marked `continued`, which the page pays for. Only the
entries a page reaches are measured. An entry no cursor can name (`resumable`: a key with
thousands of characters of text, such as a pushed set's tag) is never served, since no
page could read on past it.

The cursor is `{"v": 1, "ph": <phase>, "k": <the last key served>, "t": <when the first
page read the stats, ms>, "g": <the digest of the first page's entries>, "f": <the
filters digest>}` in the envelope `server.core.cursor_envelope`. It holds a position,
never a scope: every page reads what its caller may read now.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Literal, get_args

from server.core import cursor_envelope
from server.core.datetimes import UNIX_EPOCH
from server.core.errors import CursorInvalidError

Phase = Literal["cards", "pending", "described", "undescribed", "summary", "pushed"]
PHASES: Final[tuple[Phase, ...]] = get_args(Phase)
_RANK: Final = {phase: n for n, phase in enumerate(PHASES)}
# not a setting: the cursor's wire bound, far above the longest key an entry sorts by
MAX_CURSOR_CHARS: Final = 4096
# The order of the card types inside one namespace.
TYPE_RANK: Final = {"source": 0, "registration": 1, "repository_set": 2}
# What an entry adds to a list beside its own characters: the separator before it.
SEPARATOR_CHARS: Final = len(", ")
DIGEST_CHARS: Final = 32
# not a setting: the waiting start of a channel whose start was not recorded, past any
# time a key holds, so it sorts after every other.
UNKNOWN_SINCE_MS: Final = 2**53
# The latest time a cursor holds: the last millisecond of a DateTime64(3), which a
# datetime holds too, so a later time is refused rather than read past either's range.
_LATEST_MS: Final = (
    datetime(2299, 12, 31, 23, 59, 59, 999000, tzinfo=UTC) - UNIX_EPOCH
) // timedelta(milliseconds=1)
# The text a key may hold that every cursor holds, at most six JSON bytes a character:
# only a longer key is encoded to learn whether a cursor can name it.
_SHORT_TEXT: Final = 256
_POSITION = "a phase, a sort key, a time and a generation"
_DIGEST_RE = re.compile(rf"[0-9a-f]{{{DIGEST_CHARS}}}")

# The types of each phase's key, in order, which a cursor's key must match.
_SHAPES: Final[dict[Phase, tuple[type, ...]]] = {
    "cards": (int, int, str),
    "pending": (int, int, int, str, str),
    "described": (int, int, int, str, str),
    "undescribed": (int, int, int, str, str),
    "summary": (int, str),
    "pushed": (int, int, int, str),
}

Key = tuple[str | int, ...]
# A card's identity: (namespace, type, name).
CardId = tuple[str, str, str]
# Where an entry sorts in the answer: its phase's rank, then its key.
Place = tuple[int, Key]


@dataclass(frozen=True, slots=True)
class Entry:
    phase: Phase
    key: Key  # unique inside the phase
    value: Any  # what the page serves: a card, an item, a waiting channel, a line, a set
    # The card it belongs to; a card's own identity for a card; None for a summary line
    # or a pushed set, which belong to none.
    card: CardId | None = None
    # What a card edit changes of the entry and its key does not hold (its text, its
    # tags), any JSON value, which `entries_digest` folds in; None for an entry no card
    # edit changes.
    version: Any = None

    @property
    def place(self) -> Place:
        return (_RANK[self.phase], self.key)


def card_sort_key(ns_rank: int, card_type: str, name: str) -> Key:
    return (ns_rank, TYPE_RANK[card_type], name)


def pending_sort_key(
    since_ms: int | None, ns_rank: int, type_rank: int, card: str, item: str
) -> Key:
    """The longest waiting first, one whose start was not recorded last; then by card
    (its namespace's rank, its type's and its name) and item key."""
    return (UNKNOWN_SINCE_MS if since_ms is None else since_ms, ns_rank, type_rank, card, item)


def item_sort_key(documents: int, ns_rank: int, type_rank: int, card: str, item: str) -> Key:
    """The most documents first, an item shown by name alone counting none; then by card
    and item key."""
    return (-documents, ns_rank, type_rank, card, item)


def summary_sort_key(ns_rank: int, source: str) -> Key:
    return (ns_rank, source)


def pushed_sort_key(ns_rank: int, documents: int, newest_ms: int, tag: str) -> Key:
    """The most documents first, then the newest."""
    return (ns_rank, -documents, -newest_ms, tag)


def entry_cost(chars: int) -> int:
    """What an entry of `chars` characters adds to a list."""
    return chars + SEPARATOR_CHARS


# The characters an entry adds to a page, its separator included (`entry_cost`).
Measure = Callable[[Entry], int]


class PageTooSmall(ValueError):
    """The room holds not one entry: the first needs `least` characters."""

    def __init__(self, least: int) -> None:
        super().__init__(f"the first entry needs {least} characters")
        self.least = least


@dataclass(frozen=True, slots=True)
class FillResult:
    # The entries the page serves, in order.
    kept: list[Entry]
    # Where the next page starts after; None when the page ends the answer.
    next_at: Place | None
    # The entries after the page.
    remaining: int


def fill(
    entries: Iterable[Entry],
    *,
    room: int | None,
    start: Place | None,
    most: int,
    measure: Measure,
    header: Measure,
) -> FillResult:
    """The page of `entries` after `start` (None: from the first) that `room` characters
    hold (None: no bound, nothing measured), at most `most` entries. An entry of a card
    the page does not serve also pays for its card's header (`header` of the card's
    entry). Raises `PageTooSmall` when an entry is left and the room holds not its
    first."""
    ordered = sorted(entries, key=lambda e: e.place)
    cards = {e.card: e for e in ordered if e.phase == "cards"}
    todo = ordered if start is None else [e for e in ordered if e.place > start]
    kept: list[Entry] = []
    shown: set[CardId] = set()
    left = room
    for e in todo:
        if len(kept) >= most:
            break
        if left is not None:
            cost = measure(e)
            if e.phase != "cards" and e.card in cards and e.card not in shown:
                cost += header(cards[e.card])
            if cost > left:
                if not kept:
                    raise PageTooSmall(cost)
                break
            left -= cost
        kept.append(e)
        if e.card is not None:
            shown.add(e.card)
    rest = len(todo) - len(kept)
    return FillResult(kept, kept[-1].place if rest and kept else None, rest)


def entries_digest(entries: Iterable[Entry]) -> str:
    """The digest of every entry's place and version, in order: two reads that would
    serve the same entries in the same order, none of them edited, digest alike."""
    held = [(e.place, e.version) for e in sorted(entries, key=lambda e: e.place)]
    text = json.dumps(held, separators=(",", ":"), ensure_ascii=False, sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()[:DIGEST_CHARS]


@dataclass(frozen=True, slots=True)
class CatalogPosition:
    phase: int  # the rank of the phase of the last entry served
    key: Key  # the last entry's key
    at_ms: int  # when the first page read the stats, ms: a later page reads those written by then
    generations: str  # the first page's `entries_digest`

    @property
    def place(self) -> Place:
        return (self.phase, self.key)


def encode_position(p: CatalogPosition, digest: str) -> str:
    fields = {"ph": p.phase, "k": list(p.key), "t": p.at_ms, "g": p.generations}
    return cursor_envelope.pack(fields, digest)


def _key_bytes(e: Entry) -> int:
    """The bytes of `e`'s key in a cursor, which `cursor_envelope.pack` writes as compact
    UTF-8 JSON: a character outside ASCII takes two to four."""
    return len(json.dumps(list(e.key), separators=(",", ":"), ensure_ascii=False).encode())


def longest_cursor(entries: Sequence[Entry], at_ms: int, generations: str) -> int:
    """The characters of the longest cursor a page of `entries` can end with: its key's
    bytes are the one part that varies, and the envelope's base64 grows with them."""
    if not entries:
        return 0
    longest = max(entries, key=_key_bytes)
    position = CatalogPosition(_RANK[longest.phase], longest.key, at_ms, generations)
    return len(encode_position(position, "0" * 64)) + 4  # room for a longer phase or time


def resumable(e: Entry) -> bool:
    """Whether a page can end at `e`: the cursor naming it, at the latest time, is within
    MAX_CURSOR_CHARS, so `decode_position` takes it back. An item's key holds its card's,
    so an item of a card no cursor can name is none either."""
    if sum(len(v) for v in e.key if isinstance(v, str)) <= _SHORT_TEXT:
        return True
    at = CatalogPosition(_RANK[e.phase], e.key, _LATEST_MS, "0" * DIGEST_CHARS)
    return len(encode_position(at, "0" * 64)) <= MAX_CURSOR_CHARS


def _is_key(value: object) -> bool:
    """A key's parts: integers and texts, each text bounded by the cursor's own length."""
    return (
        isinstance(value, list)
        and 0 < len(value) <= max(len(s) for s in _SHAPES.values())
        and all(
            (isinstance(v, int) and not isinstance(v, bool) and abs(v) < 2**63)
            or isinstance(v, str)
            for v in value
        )
    )


def _is_digest(value: object) -> bool:
    return isinstance(value, str) and bool(_DIGEST_RE.fullmatch(value))


def decode_position(cursor: str, digest: str) -> CatalogPosition:
    """The position `cursor` names, for a request whose filters digest to `digest`,
    refused as `cursor_envelope.unpack` refuses it; a key whose parts are not its phase's
    is refused too, so it is never compared with another phase's."""
    fields = cursor_envelope.unpack(
        cursor,
        {
            "ph": cursor_envelope.whole_to(len(PHASES) - 1),
            "k": _is_key,
            "t": cursor_envelope.whole_to(_LATEST_MS),
            "g": _is_digest,
        },
        digest,
        MAX_CURSOR_CHARS,
        position=_POSITION,
    )
    key = tuple(fields["k"])
    shape = _SHAPES[PHASES[fields["ph"]]]
    if len(key) != len(shape) or not all(type(v) is t for v, t in zip(key, shape, strict=True)):
        raise CursorInvalidError(
            f"Start again without a cursor. The cursor does not name a position: {_POSITION}."
        )
    return CatalogPosition(fields["ph"], key, fields["t"], fields["g"])


__all__ = [
    "MAX_CURSOR_CHARS",
    "PHASES",
    "TYPE_RANK",
    "UNKNOWN_SINCE_MS",
    "CardId",
    "CatalogPosition",
    "Entry",
    "FillResult",
    "Key",
    "Measure",
    "PageTooSmall",
    "Phase",
    "Place",
    "card_sort_key",
    "decode_position",
    "encode_position",
    "entries_digest",
    "entry_cost",
    "fill",
    "item_sort_key",
    "longest_cursor",
    "pending_sort_key",
    "pushed_sort_key",
    "resumable",
    "summary_sort_key",
]
