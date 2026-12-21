"""Where a search hit's chunk sits in the text `knowledge.get` serves of its document by
default (`text_range`). Pure: no I/O.

A chunk records its first character and line in the stored text. The default read serves
the stored text without the passages a detected reason hid (`hidden_text.served`), so a
chunk keeps its stored range only while no such passage comes before its end: the read
cuts each one with a separator beside it, which only the whole text places.
"""

from __future__ import annotations

from collections.abc import Collection

from server.core.evidence import TextRange
from server.knowledge.domain import hidden_text


def first_cut(hidden_json: str, visible: Collection[str] = ()) -> int | None:
    """Where the first passage the default read leaves out starts in a document's stored
    text, its hidden spans being `hidden_json` and the passages a person shows to agents
    `visible`; None when the read leaves none out. Spans that do not parse: the read
    serves the stored text, so None."""
    return min(
        (s.start for s in hidden_text.spans_of(hidden_json) if hidden_text.excluded(s, visible)),
        default=None,
    )


def text_range(
    char_start: int, text: str, line_start: int | None, cut: int | None
) -> TextRange | None:
    """The range of the chunk `text` that starts at `char_start` (-1 when the chunk
    records no place) and on `line_start` (None when not recorded) of its document's
    stored text, whose first cut (`first_cut`) is at `cut`; its last line is the one its
    last character is on. None when the chunk records no place, or when the cut comes
    before the chunk's end."""
    if char_start < 0:
        return None
    end = char_start + len(text)
    if cut is not None and cut < end:
        return None
    last = None if line_start is None else line_start + text.count("\n", 0, len(text) - 1)
    return TextRange(char_start=char_start, char_end=end, line_start=line_start, line_end=last)


__all__ = ["first_cut", "text_range"]
