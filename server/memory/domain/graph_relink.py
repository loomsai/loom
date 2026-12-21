"""The relink pass's pure parts: where a sweep stands (its cursor) and the row links it
plans for the facts it finds without one."""

from __future__ import annotations

import json
from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import NamedTuple

from server.memory.domain import triples_follow_rows as tfr

WORKER = "graph_relink"

# The legs of one namespace, in the order a sweep runs them. The first two give the
# stored row links their row's sort key; their place is one row id, never the five
# elements the build before reads as a place inside `triple_keys`.
TRIPLE_LINK_KEYS, PAIR_LINK_KEYS = "triple_link_keys", "pair_link_keys"
TRIPLE_KEYS, PAIR_KEYS, CARRIED = "triple_keys", "pair_keys", "carried"
KEPT, DECLARED = "kept", "declared_pairs"
LEGS = (TRIPLE_LINK_KEYS, PAIR_LINK_KEYS, TRIPLE_KEYS, PAIR_KEYS, CARRIED, KEPT, DECLARED)

# The hash of a link that says a row's key named a fact the row does not hold now.
NO_VALUE = ""

# The longest cursor the status row keeps (`pass_context.MAX_CURSOR`).
MAX_CURSOR = 4096  # not a setting: the width the status row stores

_COMPACT = (",", ":")

# How far the clock of the process that wrote a row may run behind the worker's.
_CLOCK_MARGIN = timedelta(minutes=5)  # not a setting: a bound on clock skew


@dataclass(frozen=True)
class Cursor:
    """Where the pass stands: the sweeps over every namespace it has finished, and in
    the sweep under way the namespace it is in, the leg of that namespace and the last
    key that leg read. Every namespace that sorts before (`org`, `namespace`) is done.
    `began` is when the sweep under way began and `since` when the one before it did
    (ISO, UTC; empty for none). `keyed` counts the sweeps finished since a sweep keys
    the row links: a read finds a link's row by that key. `orgs_began` and `orgs_since`
    are the least org registry `change_seq` the same two sweeps judged orgs by
    (`org_registry.work_seq`; 0 off a cell)."""

    sweeps: int = 0
    org: str = ""
    namespace: str = ""
    leg: str = LEGS[0]
    after: tuple[str, ...] = ()
    began: str = ""
    since: str = ""
    keyed: int = 0
    orgs_began: int = 0
    orgs_since: int = 0

    def passed(self, org: str, namespace: str) -> bool:
        """Whether a sweep that keys links has gone past the namespace."""
        return self.keyed > 0 or (org, namespace) < (self.org, self.namespace)

    def place(self) -> tuple[int, int, str, str]:
        """How far the pass is, to compare two cursors of one worker."""
        return (self.keyed, self.sweeps, self.org, self.namespace)

    def written_since(self) -> datetime | None:
        """The time from which a sweep reads key links and rows: a key link seen, or a
        row whose head was written, from `since` on, less the clock margin. None in a
        first sweep, which reads every one."""
        try:
            return datetime.fromisoformat(self.since) - _CLOCK_MARGIN if self.since else None
        except ValueError:
            return None

    def text(self) -> str:
        """The cursor as the status row stores it: ten elements, of which the build
        before reads the first eight as its own, and the last two are the registry seqs.
        What is too long to store is left blank, the last key first, then the leg, then
        the namespace: the next pass reads from the start of what is left."""
        when = [self.sweeps, self.began, self.since]
        last = [self.keyed, self.orgs_began, self.orgs_since]
        for where in (
            [self.org, self.namespace, self.leg, list(self.after)],
            [self.org, self.namespace, self.leg, []],
            [self.org, self.namespace, "", []],
            [self.org, "", "", []],
        ):
            text = json.dumps([*when, *where, *last], ensure_ascii=False, separators=_COMPACT)
            if len(text) <= MAX_CURSOR:
                return text
        return json.dumps([*when, "", "", "", [], *last], separators=_COMPACT)

    @classmethod
    def parse(cls, text: str) -> Cursor:
        """The cursor `text` stores; the start of a first sweep for none, or for one
        this class did not write. A cursor with no `keyed` was written before a sweep
        keyed links: it reads as the start of a sweep, with its count of sweeps and the
        time the sweep before began, so every namespace is swept for its links' keys."""
        try:
            parts = json.loads(text)
        except ValueError:
            return cls()
        if not isinstance(parts, list) or not parts or not isinstance(parts[0], int):
            return cls()
        sweeps = max(parts[0], 0)
        if len(parts) < 3 or not all(isinstance(p, str) for p in parts[1:5]):
            return cls(sweeps)
        began, since = parts[1], parts[2]
        if len(parts) < 8 or not isinstance(parts[7], int):
            return cls(sweeps, since=since)
        leg = parts[5] if parts[5] in LEGS else LEGS[0]
        after = parts[6] if isinstance(parts[6], list) else []
        keyed = max(parts[7], 0)
        return cls(
            sweeps,
            parts[3],
            parts[4],
            leg,
            tuple(str(a) for a in after),
            began,
            since,
            keyed,
            _seq(parts, 8),
            _seq(parts, 9),
        )


def _seq(parts: list[object], at: int) -> int:
    """The registry seq at `parts[at]`; 0, which every org's row is past, for none."""
    seq = parts[at] if len(parts) > at else 0
    return seq if isinstance(seq, int) and seq > 0 else 0


def furthest(texts: Sequence[str]) -> str:
    """Of the cursors the worker's newest passes left (`texts`, newest first), the one
    furthest along; '' for none. A pass cancelled at a lease handover writes its row
    when it stops, after the new holder wrote a later place, so the newest row alone
    can be behind."""
    return max(texts, key=lambda text: Cursor.parse(text).place(), default="")


class Candidate(NamedTuple):
    """A fact a row lacks a link for: the row, its sort key, the hash of the value it
    holds now, and the triple or the pair. A candidate read through a key link is a row
    of that link's memory key."""

    memory_id: str
    key: tfr.SortKey
    content_sha256: str
    fact: tuple[str, ...]


class PairLink(NamedTuple):
    """A link to write between a row's value and a pair of entities, with the row's
    sort key."""

    memory_id: str
    content_sha256: str
    key: tfr.SortKey
    pair: tuple[str, str]


def _triple(candidate: Candidate) -> tfr.Triple:
    subject, relation, obj = candidate.fact
    return (subject, relation, obj)


def key_link(candidate: Candidate) -> tuple[str, ...]:
    """The key link a candidate was read through: the fact and the memory key."""
    return (*candidate.fact, candidate.key.memory_key)


def whole_key_links(
    rows: Sequence[Candidate], limit: int
) -> tuple[Sequence[Candidate], tuple[str, ...] | None]:
    """The rows of one page to judge, and where the next page starts when the page was
    cut. `rows` are the (key link, row of its key) pairs read that no row link covers,
    in the order (fact, memory key, row), one more than `limit` when there are more. A
    page ends between two key links, so every such row of a key link is judged before
    a link of any of them lands; a key link with more of them than a page is read
    `limit` rows at a time; the rows of its later pages are judged after the links of
    the earlier ones landed. The place to start from is a key link and the last row
    read of it, empty for a key link read whole. None: nothing was cut."""
    if len(rows) <= limit:
        return rows, None
    cut = key_link(rows[limit])
    whole = [row for row in rows[:limit] if key_link(row) != cut]
    if whole:
        return whole, (*key_link(whole[-1]), "")
    return rows[:limit], (*cut, rows[limit - 1].memory_id)


def key_triple_links(
    candidates: Iterable[Candidate], held: Mapping[tfr.Triple, Collection[str]]
) -> list[tfr.RowLink]:
    """A link for each triple a row's key names and no link of the row does. `held`
    maps a triple to the ids of the rows that hold it now. A row that holds it is linked
    at its current value, as the triple plane links a row to a triple it did not state
    for that value (`inferred`), so the row still reads as one whose extractor linked
    nothing. A row that does not is linked at no value."""
    return sorted(
        {
            tfr.RowLink(c.memory_id, c.content_sha256, c.key, _triple(c), True)
            if c.memory_id in held.get(_triple(c), ())
            else tfr.RowLink(c.memory_id, NO_VALUE, c.key, _triple(c), False)
            for c in candidates
        }
    )


def held_triple_links(
    candidates: Iterable[Candidate], held: Mapping[tfr.Triple, Collection[str]]
) -> list[tfr.RowLink]:
    """A link at the row's current value for each triple it links only at another value
    and holds now by its key's link (`held`, as `key_triple_links` reads it)."""
    return sorted(
        {
            tfr.RowLink(c.memory_id, c.content_sha256, c.key, _triple(c), True)
            for c in candidates
            if c.memory_id in held.get(_triple(c), ())
        }
    )


def key_pair_links(
    candidates: Iterable[Candidate], held: Collection[tuple[str, str, str]]
) -> list[PairLink]:
    """A link for each pair a row's key names and no link of the row does: at the row's
    current value when the row holds the pair now (`held`: memory_id, entity_a,
    entity_b), at no value otherwise."""
    return sorted(
        {
            PairLink(
                c.memory_id,
                c.content_sha256 if (c.memory_id, *c.fact) in held else NO_VALUE,
                c.key,
                (c.fact[0], c.fact[1]),
            )
            for c in candidates
        }
    )


def declared_pair_links(
    candidates: Iterable[Candidate], named: Mapping[str, Collection[str]]
) -> list[PairLink]:
    """A link at the row's current value for each pair it links only at another value
    whose two entities the row stores and its value still names (`named`, by row id)."""
    return sorted(
        {
            PairLink(c.memory_id, c.content_sha256, c.key, (c.fact[0], c.fact[1]))
            for c in candidates
            if set(c.fact) <= set(named.get(c.memory_id, ()))
        }
    )


def rows_to_complete(
    candidates: Iterable[Candidate], held: Collection[tuple[str, str, str]]
) -> set[str]:
    """The rows that hold one of their candidate pairs now. A row's first link at its
    current value makes it a row with links of its own, which holds only what it
    links, so every pair such a row holds is linked in the insert that links the first."""
    return {c.memory_id for c in candidates if (c.memory_id, *c.fact) in held}


def batches(links: list[PairLink], size: int) -> list[list[PairLink]]:
    """`links` (sorted by row) cut into inserts of about `size`, never between two links
    of one row."""
    out: list[list[PairLink]] = []
    for link in links:
        same_row = bool(out) and out[-1][-1].memory_id == link.memory_id
        if out and (same_row or len(out[-1]) < size):
            out[-1].append(link)
        else:
            out.append([link])
    return out
