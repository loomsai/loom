"""A document's lines, as knowledge.get `lines` numbers them. Pure: no I/O.

`split_lines` is the one definition of a line: every surface that numbers a document's
lines counts them with it."""

from __future__ import annotations

from array import array
from bisect import bisect_left

from server.core.errors import ValidationError

LINES_MAX = 2_000  # not a setting: the bound on one range a read returns

LINES_PAST_TIME = (
    "knowledge.get reads lines of the document as it is now: send lines without "
    "revision or known_as_of"
)


def split_lines(text: str) -> list[str]:
    """`text` split on '\\n'. A '\\r' that ends a line belongs to its line break, not to
    the line; a text that ends with a line break has no empty last line; '' has no line.
    A '\\r' inside a line stays. Never `str.splitlines()`, which also splits on '\\v',
    '\\f', '\\x1c'-'\\x1e', '\\x85' and the Unicode line and paragraph separators."""
    if not text:
        return []
    parts = text.split("\n")
    if parts[-1] == "":
        parts.pop()
    if "\r" not in text:  # one scan in C; the strip below costs about as much as the split
        return parts
    return [p[:-1] if p.endswith("\r") else p for p in parts]


class LineIndex:
    """The lines of a UTF-8 text as `split_lines` counts them, held as the offsets of its
    line feeds: a line is decoded when it is read, so no list of lines and no `str` of the
    whole text exists. Lines are numbered from 1 by `line_of` and `end_of`, and read from 0
    by index, as a list is."""

    __slots__ = ("_data", "_feeds", "_count")

    def __init__(self, data: bytes) -> None:
        self._data = data
        feeds = array("I")
        at = data.find(b"\n")
        while at != -1:
            feeds.append(at)
            at = data.find(b"\n", at + 1)
        self._feeds = feeds
        # Text after the last line feed is one more line.
        self._count = len(feeds) + (1 if data and not data.endswith(b"\n") else 0)

    def __len__(self) -> int:
        return self._count

    def __getitem__(self, i: int) -> str:
        """Line `i + 1`, without its line break."""
        if not 0 <= i < self._count:
            raise IndexError(i)
        start = self._feeds[i - 1] + 1 if i else 0
        line = self._data[start : self.end_of(i + 1)]
        return (line[:-1] if line.endswith(b"\r") else line).decode("utf-8")

    def line_of(self, offset: int) -> int:
        """The number of the line that holds the byte at `offset` (a line feed belongs to
        the line it ends)."""
        return bisect_left(self._feeds, offset) + 1

    def end_of(self, line: int) -> int:
        """The offset of line `line`'s line feed, or the text's length for a last line
        without one."""
        return self._feeds[line - 1] if line <= len(self._feeds) else len(self._data)


def check_range(start: int, end: int) -> None:
    """ValidationError (422, reason `bad_lines`) for a range that ends before it starts or
    spans more than LINES_MAX lines."""
    if end < start:
        raise ValidationError("lines.end must be at least lines.start", reason="bad_lines")
    if end - start + 1 > LINES_MAX:
        raise ValidationError(
            f"lines asks for {end - start + 1} lines; one read returns at most {LINES_MAX}: "
            "read the rest with a next range",
            reason="bad_lines",
        )


def select_lines(text: str, start: int, end: int) -> tuple[str, int]:
    """Lines `start`..`end` (from 1, both included) of `text` joined with '\\n', and the
    text's line count. An `end` past the last line stops there; a `start` past it gives ''."""
    lines = split_lines(text)
    return "\n".join(lines[start - 1 : end]), len(lines)


__all__ = [
    "LINES_MAX",
    "LINES_PAST_TIME",
    "LineIndex",
    "check_range",
    "select_lines",
    "split_lines",
]
