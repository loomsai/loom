"""A text's length as JSON writes it, and the longest run of a text whose JSON fits a
room, found without writing any candidate run whole.

A length is the one `json.dumps` writes, without the two quotes. A quote, a backslash and
a control character below U+0020 are escaped either way, in 2 characters (`\\"`, `\\\\`,
`\\b`, `\\f`, `\\n`, `\\r`, `\\t`) or else 6. With `ascii` every other character outside
printable ASCII is escaped too, in 6 characters, or 12 for one past the Basic Multilingual
Plane, as `json.dumps` writes by default and MCP's `units.reply_chars` measures a reply;
without it such a character is written as itself, as compact HTTP JSON writes it.
"""

from __future__ import annotations

from json.encoder import encode_basestring, encode_basestring_ascii
from typing import Final

# Characters escaped at a time when fitting a run.
_BLOCK: Final = 4096


def escaped_len(text: str, *, ascii: bool = True) -> int:
    """`text`'s length as JSON writes it, without its quotes."""
    return len(encode_basestring_ascii(text) if ascii else encode_basestring(text)) - 2


def fitting_end(text: str, start: int, end: int, room: int, *, ascii: bool = True) -> int:
    """The end of the longest run of text[start:end] from `start` whose escaped length is
    at most `room`: whole blocks by their escaped length, then a halving search inside the
    block that passes the room. `start` when not one character fits."""
    for at in range(start, end, _BLOCK):
        block = text[at : min(at + _BLOCK, end)]
        size = escaped_len(block, ascii=ascii)
        if size <= room:
            room -= size
            continue
        lo, hi = 0, len(block)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if escaped_len(block[:mid], ascii=ascii) <= room:
                lo = mid
            else:
                hi = mid - 1
        return at + lo
    return end


__all__ = ["escaped_len", "fitting_end"]
