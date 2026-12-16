"""Blocking keys of an entity name: the short strings the alias map's resolver files a
stored name under (`loom.entity_name_keys`), and the ones a new name reads.

Two names the resolver may join share at least one key, so a new name reads the stored
names filed under its own keys, never the namespace: the namespace's size and the order
its names arrived in change no decision (docs/features/entity-graph.md).

| Kind | Filed for | Key | Finds |
| --- | --- | --- | --- |
| `c` | every name | its compact form | spellings that differ in case, `-`, `_` or spaces |
| `i` | identifiers | `<kind>:<identifier key>` | another spelling of the identifier |
| `x` | file names | each suffix after a `/` that still holds one | the file under a shorter root |
| `e` | error names | the key without separators | error names that differ only there |
| `p`, `s` | other names, compact of 10+ | its first / last 5 characters | one edit, compact form |
| `q`, `r` | other names of 10+ | its first / last 5 characters | one edit on the name |
| `w` | every name | the name | a whole-name lookup |
| `t` | names with a separator | each part between separators | a segment or word lookup |

Why the windows cover one edit: `entity_similarity` takes the larger of two `2M/T`
ratios, over the names and over their compact forms. On either form one insertion or
deletion passes the fuzzy gate (0.95) only at 10 characters or more, and one
substitution at 20. At 10 or more, an edit leaves the first or the last 5 characters of
that form as they were, and the lengths differ by one at most, so the pair shares a
window key at a length the new name reads. Two insertions or deletions pass from 21
characters, and a new name reads two lengths either side, so such a pair is found while
both edits fall outside one of its ends.

Pure."""

from __future__ import annotations

import re
from typing import Final, Literal, NamedTuple

from server.memory.domain.graph_quality import (
    compact_canonical,
    error_key,
    has_file_extension,
    identifier_key,
    identifier_kind,
)

KeyKind = Literal["c", "i", "x", "e", "p", "s", "q", "r", "w", "t"]
# The kinds whose keys match only at the lengths a new name reads (`QueryKey.windowed`).
WINDOW_KINDS: Final = ("p", "s", "q", "r")

# not a setting: an edit leaves one end of this length intact in a name of WINDOW_MIN_LEN
WINDOW: Final = 5
# not a setting: below it the fuzzy gate (0.95) admits no edit, so a name files no window key
WINDOW_MIN_LEN: Final = 10
# A window key is read at the new name's length and this many either side.
# not a setting: the length difference two insertions or deletions make
WINDOW_SPAN: Final = 2
# Hyphen first: the same text is a character class in Python and in ClickHouse's RE2.
TOKEN_SPLIT: Final = re.compile(r"[-/._ ]+")
# The lengths a key that is no window matches.
ANY_LENGTH: Final = (0, 65535)


class NameKey(NamedTuple):
    """One key a stored name is filed under. `clen` is the length of the form a window
    key was cut from, else the length of the name."""

    kind: KeyKind
    key: str
    clen: int


class QueryKey(NamedTuple):
    """One key a new name reads, and the lengths (`clen`) its matches may have."""

    kind: KeyKind
    key: str
    lo: int
    hi: int

    @property
    def windowed(self) -> bool:
        return (self.lo, self.hi) != ANY_LENGTH


def name_keys(name: str) -> list[NameKey]:
    """The keys the stored name `name` (a canonical entity name) is filed under."""
    n = len(name)
    compact = compact_canonical(name)
    keys = [NameKey("c", compact, n)] if compact else []
    kind = identifier_kind(name)
    if kind:
        key = identifier_key(name)
        keys.append(NameKey("i", f"{kind}:{key}", n))
        if kind == "file":
            keys += (NameKey("x", suffix, n) for suffix in _suffixes(key))
        elif kind == "error":
            keys.append(NameKey("e", error_key(key), n))
    else:
        keys += (NameKey(kind_, key_, len(form)) for kind_, key_, form in _ends(name, compact))
    whole, *parts = token_keys(name)
    keys.append(NameKey("w", whole, n))
    keys += (NameKey("t", part, n) for part in parts)
    return list(dict.fromkeys(keys))


def query_keys(mention: str) -> list[QueryKey]:
    """The keys the new name `mention` reads: its own `c`, `i` and `e` keys; the `x` key
    that finds it under a longer root; a file's shorter roots and its cuts inside its
    last segment, as `i` and `w` keys; and the window keys of a name that is no
    identifier, at its own length and `WINDOW_SPAN` either side."""
    compact = compact_canonical(mention)
    keys = [QueryKey("c", compact, *ANY_LENGTH)] if compact else []
    kind = identifier_kind(mention)
    key = identifier_key(mention)
    if kind:
        keys.append(QueryKey("i", f"{kind}:{key}", *ANY_LENGTH))
        if kind == "error":
            keys.append(QueryKey("e", error_key(key), *ANY_LENGTH))
        elif kind == "file":
            # A stored file this one holds under a longer root, or cut short inside its
            # last segment: filed under `i` when it is a file itself, else under `w`.
            for shorter in (*_suffixes(key), *_cuts(key)):
                keys += (
                    QueryKey("i", f"file:{shorter}", *ANY_LENGTH),
                    QueryKey("w", shorter, *ANY_LENGTH),
                )
    else:
        keys += (
            QueryKey(kind_, key_, len(form) - WINDOW_SPAN, len(form) + WINDOW_SPAN)
            for kind_, key_, form in _ends(mention, compact)
        )
    if "/" in key:
        keys.append(QueryKey("x", key, *ANY_LENGTH))
    return list(dict.fromkeys(keys))


def prefix_range(mention: str) -> str | None:
    """The `i` key prefix of the stored files whose name continues the new name `mention`
    inside its last segment (`a/b/decis` for `a/b/decisions.py`): their keys start with
    it and hold no `/` after it. None when no file can: a name with a file extension is a
    whole file name, one without a `/` names no path, and a URL is no file."""
    key = identifier_key(mention)
    if "/" not in key or has_file_extension(key) or identifier_kind(mention) == "url":
        return None
    return f"file:{key}"


def token_keys(name: str) -> list[str]:
    """`w` and `t` keys: the name, then each part between separators that differs from it,
    so "the name or one of its parts starts with p" is "some key starts with p"."""
    parts = (part for part in TOKEN_SPLIT.split(name) if part and part != name)
    return list(dict.fromkeys((name, *parts)))


def matched(keys: list[QueryKey], filed: list[tuple[str, str, int, str]]) -> set[str]:
    """The names of `filed` ((kind, key, clen, name) rows a key read answered) that one
    of `keys` matches, at a length it allows."""
    allowed: dict[tuple[str, str], tuple[int, int]] = {(q.kind, q.key): (q.lo, q.hi) for q in keys}
    out: set[str] = set()
    for kind, key, clen, name in filed:
        bounds = allowed.get((kind, key))
        if bounds is not None and bounds[0] <= clen <= bounds[1]:
            out.add(name)
    return out


def _ends(name: str, compact: str) -> list[tuple[KeyKind, str, str]]:
    """The window keys of a name that is no identifier, with the form each is cut from:
    `p` and `s` from the compact form, `q` and `r` from the name, each form of
    `WINDOW_MIN_LEN` or more."""
    out: list[tuple[KeyKind, str, str]] = []
    forms: tuple[tuple[KeyKind, KeyKind, str], ...] = (("p", "s", compact), ("q", "r", name))
    for first, last, form in forms:
        if len(form) >= WINDOW_MIN_LEN:
            out += ((first, form[:WINDOW], form), (last, form[-WINDOW:], form))
    return out


def _suffixes(key: str) -> list[str]:
    """Each proper suffix of a file's key that starts after a `/` and still holds one:
    `b/c/d.py` and `c/d.py` for `a/b/c/d.py`."""
    out = []
    at = key.find("/")
    while at != -1 and "/" in key[at + 1 :]:
        out.append(key[at + 1 :])
        at = key.find("/", at + 1)
    return out


def _cuts(key: str) -> list[str]:
    """Each prefix of a file's key that ends inside its last segment and has
    `WINDOW_MIN_LEN` characters or more: a name cut at a length cap. A shorter cut
    leaves the fuzzy gate no room."""
    start = key.rfind("/") + 1
    return [key[:end] for end in range(max(start + 1, WINDOW_MIN_LEN), len(key))]
