"""A document's sections with keys that survive edits, and their addresses.

A section key names one section across revisions, so an anchor or a mark stays on its
section when a heading is renamed, promoted or moved. `keyed` carries keys from the
previous parse record: by an explicit `{#id}`, by place, by an unchanged body, and by a
similar body for a renamed heading whose text was edited too. Keys are compared only
inside one document. An address is how a person names a section: its title, or its path
when the title is not unique.

Pure: no I/O.
"""

from __future__ import annotations

import hashlib
import re
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import NamedTuple

from server.knowledge.domain.section_split import (
    EMPTY_BODY_SHA256,
    SEPARATOR,
    HashedSection,
    hashed_sections,
    normalize_body,
)

DOCUMENT_KEY = ""  # the document level
PREAMBLE_KEY = "^"
ALT_SEPARATOR = " › "
PREAMBLE_ADDRESS = "(preamble)"
_SIMILAR = 0.6  # not a setting: successor._CLOSE's band for an edited heading rename
# not a setting: beyond this many unmatched sections on either side, none is carried by similarity
_CARRY_MAX = 64
# not a setting: beyond this many words on either unmatched side, none is carried by similarity
_CARRY_WORDS_MAX = 8_000
_SUFFIX = re.compile(r"^(?P<head>.*?) \[(?P<n>[2-9]|[1-9]\d+)\]$")


@dataclass(frozen=True)
class DocSection:
    key: str
    path: tuple[str, ...]
    ordinal: int
    depth: int
    start: int
    end: int
    body_sha256: str
    anchor_id: str = ""  # the heading's explicit `{#id}`
    subtree_sha256: str = ""  # '' unless the own body is empty
    token_sha256: str = ""

    @property
    def text_hash(self) -> str:
        """The section's text hash: its subtree's when its own body is empty."""
        return self.subtree_sha256 or self.body_sha256


class SectionCol(NamedTuple):
    """One element of a parse record's `sections` column, in its column order."""

    key: str
    path: list[str]
    ordinal: int
    depth: int
    start: int
    end: int
    body_sha256: str
    anchor_id: str
    subtree_sha256: str
    token_sha256: str


def first_key(source_uri: str, path: tuple[str, ...], ordinal: int) -> str:
    """The key a section gets when no previous section carries to it."""
    seed = f"{source_uri}\0{SEPARATOR.join(path)}\0{ordinal}"
    return "s" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:16]


def from_record(rows: Sequence[SectionCol]) -> list[DocSection]:
    """A parse record's `sections` column back as sections."""
    return [
        DocSection(
            c.key,
            tuple(c.path),
            c.ordinal,
            c.depth,
            c.start,
            c.end,
            c.body_sha256,
            c.anchor_id,
            c.subtree_sha256,
            c.token_sha256,
        )
        for c in rows
    ]


def to_record(sections: Sequence[DocSection]) -> list[SectionCol]:
    """The parse record's `sections` tuples of `sections`."""
    return [
        SectionCol(
            s.key,
            list(s.path),
            s.ordinal,
            s.depth,
            s.start,
            s.end,
            s.body_sha256,
            s.anchor_id,
            s.subtree_sha256,
            s.token_sha256,
        )
        for s in sections
    ]


class _Carry:
    """Which new sections took which previous key, while `keyed` runs its steps."""

    def __init__(self, new: Sequence[HashedSection], previous: Sequence[DocSection]) -> None:
        self.new = new
        self.previous = previous
        self.keys: list[str] = [PREAMBLE_KEY if not h.path else "" for h in new]
        # The previous preamble is never carried to a heading.
        self.taken_old: set[int] = {j for j, p in enumerate(previous) if not p.path}

    def pair(self, i: int, j: int) -> None:
        self.keys[i] = self.previous[j].key
        self.taken_old.add(j)

    def free_new(self) -> list[int]:
        return [i for i, key in enumerate(self.keys) if not key]

    def free_old(self) -> list[int]:
        return [j for j in range(len(self.previous)) if j not in self.taken_old]


def _by_explicit_id(c: _Carry) -> None:
    """Step 0: a heading's `{#id}` takes the key of the previous section with that id,
    whatever its path or depth; an id used twice carries to its first use only."""
    old_by_id: dict[str, int] = {}
    for j in c.free_old():
        old_by_id.setdefault(c.previous[j].anchor_id, j)
    old_by_id.pop("", None)
    used: set[str] = set()
    for i in c.free_new():
        anchor = c.new[i].anchor_id
        if anchor and anchor not in used and anchor in old_by_id:
            c.pair(i, old_by_id[anchor])
        used.add(anchor)


def _by_place(c: _Carry) -> None:
    """Step 1: the same path and ordinal keeps the key, unless the body changed and the old
    body (not empty) is now at exactly one other heading: step 2 then carries it there, so
    two swapped headings, or a renamed one whose old title a new heading took, keep their
    bodies' keys."""
    free = c.free_new()
    body_count: dict[str, int] = defaultdict(int)
    for i in free:
        body_count[c.new[i].body_sha256] += 1
    old_at = {(c.previous[j].path, c.previous[j].ordinal): j for j in c.free_old()}
    for i in free:
        h = c.new[i]
        j = old_at.get((h.path, h.ordinal))
        if j is None:
            continue
        old = c.previous[j].body_sha256
        if h.body_sha256 != old and old != EMPTY_BODY_SHA256 and body_count[old] == 1:
            continue
        c.pair(i, j)


def _by_body(c: _Carry) -> None:
    """Step 2: a body hash held by exactly one free section on each side carries, at any
    depth. Never the empty body's hash: every empty heading has it."""
    new_by: dict[str, list[int]] = defaultdict(list)
    old_by: dict[str, list[int]] = defaultdict(list)
    for i in c.free_new():
        new_by[c.new[i].body_sha256].append(i)
    for j in c.free_old():
        old_by[c.previous[j].body_sha256].append(j)
    for body, news in new_by.items():
        olds = old_by.get(body, [])
        if body != EMPTY_BODY_SHA256 and len(news) == 1 and len(olds) == 1:
            c.pair(news[0], olds[0])


def _words(body: str) -> set[str]:
    normal = normalize_body(body)
    return set(normal.split(" ")) if normal else set()


def _jaccard(a: set[str], b: set[str]) -> float:
    """The word-set Jaccard score; 0 when the size ratio alone keeps it under _SIMILAR."""
    small, large = (a, b) if len(a) <= len(b) else (b, a)
    if not small or len(small) / len(large) < _SIMILAR:
        return 0.0
    common = sum(1 for word in small if word in large)
    return common / (len(a) + len(b) - common)


def _by_similar_body(c: _Carry, text: str, previous_text: str) -> None:
    """Step 3: of the rest, two sections at most one level apart whose word sets are each
    other's best Jaccard match, at _SIMILAR or above, carry (a heading renamed and its
    body edited). Ties break by text order."""
    news, olds = c.free_new(), c.free_old()
    if not news or not olds or max(len(news), len(olds)) > _CARRY_MAX:
        return
    new_words = {i: _words(text[c.new[i].start : c.new[i].end]) for i in news}
    old_words = {j: _words(previous_text[c.previous[j].start : c.previous[j].end]) for j in olds}
    for side in (new_words, old_words):
        if sum(len(w) for w in side.values()) > _CARRY_WORDS_MAX:
            return
    scores = {
        (i, j): _jaccard(new_words[i], old_words[j])
        for i in news
        for j in olds
        if abs(c.new[i].depth - c.previous[j].depth) <= 1
    }
    best_old = {i: max(olds, key=lambda j: (scores.get((i, j), 0.0), -j)) for i in news}
    best_new = {j: max(news, key=lambda i: (scores.get((i, j), 0.0), -i)) for j in olds}
    for i, j in best_old.items():
        if best_new[j] == i and scores.get((i, j), 0.0) >= _SIMILAR:
            c.pair(i, j)


def keyed(
    source_uri: str,
    text: str,
    previous: Sequence[DocSection],
    *,
    previous_text: str = "",
    shape: str | None = None,
) -> list[DocSection]:
    """The sections of `text` with keys carried from `previous` (the last parse record's
    sections). `previous_text` is passed only when it is the exact text `previous` was
    parsed from; it lets a renamed heading with an edited body keep its key. A section
    nothing carries to gets `first_key`, with `~2`, `~3` when that key is taken. `shape`
    is `text` with its hidden passages blanked (`hashed_sections`)."""
    new = hashed_sections(text, shape=shape)
    c = _Carry(new, previous)
    _by_explicit_id(c)
    _by_place(c)
    _by_body(c)
    if previous_text:
        _by_similar_body(c, text, previous_text)
    taken = {key for key in c.keys if key}
    for i in c.free_new():
        base = key = first_key(source_uri, new[i].path, new[i].ordinal)
        n = 2
        while key in taken:
            key, n = f"{base}~{n}", n + 1
        c.keys[i] = key
        taken.add(key)
    return [
        DocSection(
            key,
            h.path,
            h.ordinal,
            h.depth,
            h.start,
            h.end,
            h.body_sha256,
            h.anchor_id,
            h.subtree_sha256,
            h.token_sha256,
        )
        for key, h in zip(c.keys, new, strict=True)
    ]


def resolve_address(addr: str, sections: Sequence[DocSection]) -> DocSection | None:
    """The section `addr` names, as `SectionLookup.address` writes it (` › ` accepted for
    ` > `); None for '', an unknown address or an ambiguous one."""
    addr = addr.replace(ALT_SEPARATOR, SEPARATOR)
    if not addr:
        return None
    if addr == PREAMBLE_ADDRESS:
        return next((s for s in sections if not s.path), None)
    m = _SUFFIX.match(addr)
    head, n = (m["head"], int(m["n"])) if m else (addr, 1)
    by_path = [s for s in sections if s.path and SEPARATOR.join(s.path) == head]
    if found := [s for s in by_path if s.ordinal == n]:
        return found[0]
    titled = [s for s in sections if s.path and s.path[-1] == head]
    if m is None:
        return titled[0] if len(titled) == 1 else None
    if len({s.path for s in titled}) == 1:
        return next((s for s in titled if s.ordinal == n), None)
    return None


def changed_keys(before: Mapping[str, str], after: Sequence[DocSection]) -> set[str]:
    """Keys of `before` (key -> text hash) whose text hash differs in `after`, or that are
    gone. A whitespace-only or heading-only edit changes no hash."""
    now = {s.key: s.text_hash for s in after}
    return {key for key, text_hash in before.items() if now.get(key) != text_hash}


class SectionLookup:
    """One document's sections, read once: the heading section that holds an offset, the
    subsections an empty-bodied heading's text holds and how a person names a section.
    Each answer costs a bisection, a path's length or a walk over one subtree, so a caller
    asking once per marker line, anchor row or outline entry stays linear."""

    def __init__(self, sections: Sequence[DocSection]) -> None:
        self._sections = tuple(sections)
        self._heads = [s for s in sections if s.path]
        self._starts = [s.start for s in self._heads]
        self._position = {s.key: i for i, s in enumerate(self._sections)}
        self._titles = Counter(s.path[-1] for s in self._heads)
        # key -> address: the warnings of one section share one string, however long its path
        self._named: dict[str, str] = {}

    def section(self, key: str) -> DocSection | None:
        """The section `key` names; None for the document level or a key no section has."""
        i = self._position.get(key)
        return self._sections[i] if i is not None else None

    def subsections(self, key: str) -> tuple[DocSection, ...]:
        """The sections that are the empty-bodied heading `key`'s text: each one after it
        before the next one at its depth or above. () for a section with a body of its
        own, the document level or a key no section has."""
        i = self._position.get(key)
        if i is None or not self._sections[i].subtree_sha256:
            return ()
        depth, end = self._sections[i].depth, i + 1
        while end < len(self._sections) and self._sections[end].depth > depth:
            end += 1
        return self._sections[i + 1 : end]

    def at(self, offset: int) -> DocSection | None:
        """The heading section whose body holds `offset`; None above the first heading
        (an inline marker there anchors the document) and on a heading line."""
        i = bisect_right(self._starts, offset) - 1
        return self._heads[i] if i >= 0 and offset < self._heads[i].end else None

    def start(self, key: str) -> int:
        """Where the section `key` starts in the text; -1 for the document level or a key
        no section has."""
        section = self.section(key)
        return section.start if section is not None else -1

    def address(self, key: str) -> str:
        """How a person names the section `key`: its title when no other heading has it,
        else its path, with ` [n]` for the n-th sibling of one path. The preamble is
        PREAMBLE_ADDRESS; the document level, or a key no section has, ''."""
        if key not in self._named:
            self._named[key] = self._address(key)
        return self._named[key]

    def _address(self, key: str) -> str:
        section = self.section(key)
        if section is None:
            return ""
        if not section.path:
            return PREAMBLE_ADDRESS
        if self._titles[section.path[-1]] == 1:
            return section.path[-1]
        joined = SEPARATOR.join(section.path)
        return f"{joined} [{section.ordinal}]" if section.ordinal >= 2 else joined
