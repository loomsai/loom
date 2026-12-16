"""A line of a file at an older commit, placed in the file at a later one, from the hunks
of a `git diff -U0` between the two."""

from __future__ import annotations

import re
from bisect import bisect_left
from itertools import accumulate
from typing import NamedTuple

# `@@ -old_start[,old_len] +new_start[,new_len] @@`; a missing length is 1
HUNK_HEADER = r"@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@"
_HUNK = re.compile("^" + HUNK_HEADER, re.MULTILINE)


class Hunk(NamedTuple):
    old_start: int
    old_len: int
    new_start: int
    new_len: int


class Placed(NamedTuple):
    line: int  # the line in the later file
    changed: bool  # the later commit rewrote or removed the line


def hunks(diff: str) -> list[Hunk]:
    """The hunk headers of a one-file `-U0` diff, in order."""
    return [
        Hunk(int(a), int(b) if b else 1, int(c), int(d) if d else 1)
        for a, b, c, d in _HUNK.findall(diff)
    ]


class HunkIndex:
    """A file's hunks indexed so placing a line finds the hunks around it by binary search
    instead of walking the hunks above it: a caller places thousands of lines of one file
    against thousands of hunks."""

    def __init__(self, hunks_of_file: list[Hunk]) -> None:
        self.hunks = hunks_of_file  # git lists them in order, none overlapping
        self.starts = [h.old_start for h in hunks_of_file]
        # the lines the first i hunks add, less the lines they remove
        self.shifts = list(accumulate((h.new_len - h.old_len for h in hunks_of_file), initial=0))

    def placed(self, old: int) -> Placed:
        """Where line `old` of the older file is in the later one. A line no hunk touches
        moves by the lines the hunks above it add and remove. A line a hunk rewrites lands
        on the line of the hunk's new side at the same offset, or on its last line; a line
        a hunk removes lands on the line kept before the removal (line 1 for a removal at
        the top), which the later file holds also when the removal was at its end, unless
        it emptied the file."""
        i = bisect_left(self.starts, old)
        # a hunk starting at the line, or the last one above it, can hold it; a hunk of no
        # old lines inserts after its start and holds none
        for h in self.hunks[max(i - 1, 0) : i + 1]:
            if h.old_len and h.old_start <= old < h.old_start + h.old_len:
                if h.new_len == 0:  # removed: the header names the new line before the cut
                    return Placed(max(h.new_start, 1), True)
                return Placed(h.new_start + min(old - h.old_start, h.new_len - 1), True)
        return Placed(self.line(old), False)

    def line(self, old: int) -> int:
        """Where old line `old`, which no hunk changed, is in the later file, moved by the
        hunks above it."""
        return old + self.shifts[bisect_left(self.starts, old)]

    def moved_start(
        self, start: int, count: int, *, before: bool = False, after: bool = False
    ) -> int | None:
        """Where old line `start` of a diff hunk of `count` old lines is in the later file;
        None when a hunk of the index changed one of those lines or inserted lines between
        two of them. A hunk of no old lines inserts between line `start` and the next one,
        so both of those are its lines. A hunk that adds lines `before` its first old line
        or `after` its last holds the line on that side too, so a change to it or an
        insertion next to the added lines is between its lines."""
        # the hunk's lines, `low` to `high`
        low = start - 1 if before and count else start
        high = start + count - 1 if count else start + 1
        high += 1 if after and count else 0
        # only the last hunk starting above `low` can reach into them
        first = max(bisect_left(self.starts, low) - 1, 0)
        for i in range(first, len(self.hunks)):
            h = self.hunks[i]
            if h.old_start > high:
                break
            if h.old_len == 0:
                if low <= h.old_start < high:
                    return None
            elif h.old_start <= high and low < h.old_start + h.old_len:
                return None
        return self.line(start)
