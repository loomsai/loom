"""One page of a `knowledge.get` read: the span the call asks for, from where earlier
pages stopped, cut to what the reply budget leaves for its text. Pure: no I/O.

A page's text is measured as `json.dumps` writes it by default, escaping every character
outside printable ASCII (`escaped_text`, `units.reply_chars`' measure), which is never less
than either transport sends, so a fitted page fits the MCP text and the HTTP body alike. A
cut ends after the last line feed of the page's second half, else after its last space or
tab, and never between a carriage return and its line feed; a page of `lines` ends after
its last whole line, or inside a line only when that one line does not fit. The pages of a
span join, with nothing between them, to the one answer a read with no budget serves.
Offsets count characters (code points), as `content` and `range` do.
"""

from __future__ import annotations

import hashlib
from bisect import bisect_left
from dataclasses import dataclass
from typing import Final

from server.core import escaped_text

# not a setting: room for what the sent reply adds to the answer a page is measured in
# (the lean MCP rendering of the continuation, the coverage sentence, `ignored_args`)
PAGE_MARGIN_CHARS: Final = 512
# not a setting: the least text a page that a refusal's budget serves holds
PAGE_MIN_CHARS: Final = 256
# The digest characters a continuation names the text it read by.
DIGEST_CHARS: Final = 32


class PageTooSmall(ValueError):
    """The budget leaves no room for one character of the span's text."""


@dataclass(frozen=True)
class PageRequest:
    """The span a read asks for in the text, as offsets, and how far earlier pages read."""

    start: int
    end: int
    # True for a `lines` read: a page holds whole lines, joined by "\n".
    by_lines: bool = False
    # Characters of [start, end) earlier pages served.
    offset: int = 0


@dataclass(frozen=True)
class Page:
    """The part of the span one reply serves, `[start, end)` of the text."""

    start: int
    end: int
    # text[start:end], or for `lines` its line breaks written as "\n".
    content: str
    # The offsets in the text of the characters `content` leaves out: a `lines` page drops
    # the carriage return of each "\r\n" and, when it ends the span, its last line break.
    dropped: tuple[int, ...] = ()

    def at(self, offset: int) -> int:
        """Where offset `offset` of the text, between `start` and `end`, falls in
        `content`."""
        return offset - self.start - bisect_left(self.dropped, offset)


def plan_page(text: str, req: PageRequest, room: int | None) -> Page:
    """The page of `req`'s span from `req.offset` whose text takes at most `room`
    characters as measured above; None for no budget, the rest of the span. Raises
    `PageTooSmall` when `room` leaves no character of a span that has one."""
    start = min(req.start + req.offset, req.end)
    end = req.end
    if room is not None and start < end:
        end = escaped_text.fitting_end(text, start, end, room)
        if end < req.end:
            end = _snapped(text, start, end, by_lines=req.by_lines)
        if end <= start:
            raise PageTooSmall
    if req.by_lines:
        return _lines_page(text, start, end, last=end == req.end)
    return Page(start, end, text[start:end])


def version_digest(doc_id: str, text: str) -> str:
    """The digest a continuation names the text it reads by: of the document version and
    of the text served from it, so a change to either, or to the passages a read leaves
    out, tells the next page."""
    digest = hashlib.sha256(doc_id.encode())
    digest.update(b"\0")
    digest.update(text.encode("utf-8", "surrogatepass"))
    return digest.hexdigest()[:DIGEST_CHARS]


def _snapped(text: str, start: int, end: int, *, by_lines: bool) -> int:
    """A cut at `end` moved back to a break: after the page's last line feed (any for
    `lines`, else one in its second half), else, outside `lines`, after its last space or
    tab in its second half; never between a carriage return and its line feed."""
    half = start if by_lines else start + (end - start) // 2
    feed = text.rfind("\n", half, end)
    if feed != -1:
        return feed + 1
    if not by_lines:
        blank = max(text.rfind(" ", half, end), text.rfind("\t", half, end))
        if blank != -1:
            return blank + 1
    if text[end - 1 : end + 1] == "\r\n":
        return end - 1
    return end


def _lines_page(text: str, start: int, end: int, *, last: bool) -> Page:
    """A `lines` page of text[start:end]: the lines `doc_lines.split_lines` gives for it,
    each followed by "\\n" but the final one on the `last` page of the span, so a page's
    "\\r\\n" is written "\\n". Inside one line too long for a page, the characters as
    they are."""
    if start == end or (end < len(text) and text[end - 1] != "\n"):
        return Page(start, end, text[start:end])
    dropped = _finds(text, "\r\n", start, end)
    content = text[start:end].replace("\r\n", "\n")
    # The span's last line break, or a text's last carriage return, which ends its last line.
    if last and content.endswith(("\n", "\r")):
        content = content[:-1]
        dropped.append(end - 1)
    return Page(start, end, content, tuple(dropped))


def _finds(text: str, needle: str, start: int, end: int) -> list[int]:
    """The offsets of `needle` inside text[start:end], in order."""
    found = []
    at = text.find(needle, start, end)
    while at != -1:
        found.append(at)
        at = text.find(needle, at + len(needle), end)
    return found


__all__ = [
    "DIGEST_CHARS",
    "PAGE_MARGIN_CHARS",
    "PAGE_MIN_CHARS",
    "Page",
    "PageRequest",
    "PageTooSmall",
    "plan_page",
    "version_digest",
]
