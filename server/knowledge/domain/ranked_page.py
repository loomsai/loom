"""Which rows of a ranking make a page when the second sort key is read afterwards.

A ranking statement returns its first rows by `(score DESC, key)` and reads nothing
that orders two rows of one score. The page is cut at `top_k`; the rows that share
the score at the cut are a tie group, and only when the cut splits that group does a
second key (the distance) decide which of its rows are on the page. `plan` reads the
returned score bits and says which statement to send next. The bits are any integer two
rows share exactly when they tie: the bits of a BM25 score for the lexical leg, the
number of query keys a chunk holds for the exact-key leg."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from typing import Literal

# How the tie group at the cut was ordered: `none` (the cut does not split it), `rows`
# (the group ends inside the returned rows, which are read with their distances) or
# `shortlist` (the group runs to the end of a full window, so one statement orders it).
Resolution = Literal["none", "rows", "shortlist"]


@dataclass(frozen=True)
class Plan:
    resolution: Resolution
    # The leading returned rows that are on the page whatever the group's order.
    head: int
    # The returned rows of the tie group, `[start, end)`; empty when it is not split.
    start: int = 0
    end: int = 0
    # The page positions the tie group fills.
    places: int = 0
    # The score bits every row of the group has.
    bits: int = 0


def plan(bits: Sequence[int], *, top_k: int, window: int) -> Plan:
    """The page of `top_k` rows over the score bits of a ranking's first `window` rows.

    1. The row after the cut has another score, or there is none: the page is the
       first `top_k` rows.
    2. The cut splits a tie group that ends inside the returned rows (a row of another
       score follows it, or the ranking returned fewer rows than it was asked for, so
       nothing follows them): the group's rows are read too and fill its places by
       distance.
    3. The group runs to the end of a full window, so rows of it may follow: the rows
       before it are on the page and the group's places are filled by one statement
       over the group alone."""
    n = len(bits)
    if top_k <= 0:
        return Plan("none", 0)
    if n <= top_k or bits[top_k] != bits[top_k - 1]:
        return Plan("none", min(n, top_k))
    tied = bits[top_k - 1]
    start = top_k - 1
    while start > 0 and bits[start - 1] == tied:
        start -= 1
    end = top_k + 1
    while end < n and bits[end] == tied:
        end += 1
    resolution: Resolution = "shortlist" if end == n and n >= window else "rows"
    return Plan(resolution, start, start, end, top_k - start, tied)


def nearest[K](group: Sequence[tuple[float, K]], places: int) -> list[K]:
    """The `places` keys of a tie group that are on the page: the nearest by
    `(distance, key)`, so a full tie fills its places in key order."""
    return [key for _distance, key in sorted(group)[:places]]
